"""State shared by every project of one user: rests, strikes, streaks, bot checks and what the operator decided.

Reading is public, and so is using up what was decided. The code that records a decision is in
`_operator.py`; there is no public function for it.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import threading
import uuid
from contextlib import closing, contextmanager
from functools import lru_cache
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from . import __version__, site_waits
from .files import Lock, private_dir
from .keys import LimitGroup, digest

CORRECTIONS = """
CREATE TABLE IF NOT EXISTS corrections (    -- the operator: this occurrence was no bot check. One row allows one look
    id INTEGER PRIMARY KEY, check_id INTEGER NOT NULL, grp TEXT NOT NULL, job TEXT NOT NULL, target TEXT NOT NULL,
    reason TEXT NOT NULL, reference TEXT NOT NULL, recorded REAL NOT NULL, version TEXT NOT NULL,
    state TEXT NOT NULL,                    -- recorded | claimed | finished
    claimed REAL, result TEXT,
    about TEXT NOT NULL DEFAULT 'page',     -- page | lookup
    previous INTEGER                        -- the earlier look that settled nothing
);
"""
SCHEMA = """
CREATE TABLE IF NOT EXISTS groups (
    id TEXT PRIMARY KEY, label TEXT NOT NULL,
    local_until REAL NOT NULL, provider_until REAL NOT NULL,
    strikes INTEGER NOT NULL, policy_strikes INTEGER NOT NULL, block_streak INTEGER NOT NULL,
    needs_probe INTEGER NOT NULL, dropped INTEGER NOT NULL, batch INTEGER NOT NULL,
    check_until REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS checks (         -- one row per occurrence
    id INTEGER PRIMARY KEY, grp TEXT NOT NULL, label TEXT NOT NULL, kind TEXT NOT NULL,
    opened REAL NOT NULL, waiting INTEGER NOT NULL,
    state TEXT NOT NULL,                    -- the answer: open | approved | declined | used
    answered REAL, version TEXT,            -- the core version that recorded the answer
    job TEXT, target TEXT, evidence TEXT,   -- the affected target; empty in rows older than 0.1.1
    closed REAL, closed_by TEXT,            -- content | pass | correction
    about TEXT                              -- page | lookup | deleted; empty: an older row that does not say
);
CREATE TABLE IF NOT EXISTS observations (   -- every answer that was read as this check, in order of arrival
    id INTEGER PRIMARY KEY, check_id INTEGER NOT NULL, kind TEXT NOT NULL, at REAL NOT NULL,
    job TEXT, target TEXT, evidence TEXT, about TEXT
);
CREATE TABLE IF NOT EXISTS charges (        -- paid sends of every storage folder: an unknown charge is unknown everywhere
    id INTEGER PRIMARY KEY, job TEXT NOT NULL, grp TEXT NOT NULL, run TEXT NOT NULL,
    amount INTEGER NOT NULL,                -- what was reserved, or what was charged once that is known
    at REAL NOT NULL,                       -- when it was sent, or when its answer was found to be lost
    state TEXT NOT NULL,                    -- reserved | settled | uncertain
    confirmation INTEGER                    -- whose sum it counts against; empty: the caller's own money
);
CREATE TABLE IF NOT EXISTS settlements (    -- the operator: this is what an uncertain charge came to
    id INTEGER PRIMARY KEY, charge INTEGER NOT NULL, reserved INTEGER NOT NULL, settled INTEGER NOT NULL,
    reason TEXT NOT NULL, reference TEXT NOT NULL, recorded REAL NOT NULL, version TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS charges_open ON charges (job, grp, state);
CREATE TABLE IF NOT EXISTS paces (          -- the latest send to each group whose distance holds over all runs
    grp TEXT PRIMARY KEY,
    at REAL NOT NULL,                       -- by the wall clock, the only one that two processes share
    delay REAL NOT NULL                     -- the distance that was in force
);
CREATE TABLE IF NOT EXISTS confirmations (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, subject TEXT NOT NULL,
    ceiling INTEGER, expires REAL, recorded REAL NOT NULL,
    grp TEXT, version TEXT                  -- empty in rows older than 0.1.3, whose sum nobody kept
);
CREATE TABLE IF NOT EXISTS suspects (       -- pages that were neither a check nor content, by what they look like
    grp TEXT NOT NULL, label TEXT NOT NULL, mark TEXT NOT NULL, job TEXT NOT NULL, target TEXT NOT NULL,
    at REAL NOT NULL, evidence TEXT, PRIMARY KEY (grp, mark, target)
);
""" + CORRECTIONS
CHECK = "id, grp, label, kind, opened, waiting, state, version, job, target, evidence, closed, about"
CORRECTION = "id, check_id, grp, job, target, reason, reference, recorded, version, state, claimed, result, about, previous"


class StateError(RuntimeError):
    """The supplied paths cannot be used safely with this storage format."""


def state_dir() -> Path:
    path = os.environ.get("GUNSMITH_PUBLIC_STATE_DIR")
    if not path:
        raise StateError("supply an absolute shared state directory or set GUNSMITH_PUBLIC_STATE_DIR")
    return Path(path)


def _absolute(path: str | Path) -> Path:
    root = Path(path)
    if not root.is_absolute() or root.resolve() != root or root == root.parent:
        raise StateError("use an absolute, resolved, dedicated directory")
    if os.name != "posix":
        raise StateError("this storage format requires local POSIX directory locks")
    return root


@contextmanager
def _guard(root: Path):
    """Serialize inspection and first creation without touching a lock file."""
    import fcntl
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise StateError("storage requires a private directory owned by the current user")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _entries(root: Path, name: str) -> bool:
    """Accept an empty directory or a single recognized store. Never follow a link."""
    dirs = {"locks"}
    files = {name, name + "-wal", name + "-shm"}
    if name == "ledger.sqlite":
        dirs.add("output")
        files.add("targets.jsonl")
    present = set()
    for child in root.iterdir():
        try:
            st = child.lstat()
        except FileNotFoundError:
            continue  # e.g. a temporary WAL sidecar
        if st.st_nlink == 0 and child.name in (name + "-wal", name + "-shm"):
            continue  # the last connection closed between readdir and stat
        if st.st_uid != os.getuid():
            raise StateError("storage owner mismatch")
        if child.name in files and stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and not st.st_mode & 0o077:
            present.add(child.name)
        elif child.name in dirs and stat.S_ISDIR(st.st_mode):
            present.add(child.name)
            for base, subdirs, names in os.walk(child, onerror=_unreadable):
                for entry in subdirs + names:
                    info = (Path(base) / entry).lstat()
                    if info.st_uid != os.getuid() or not (stat.S_ISDIR(info.st_mode)
                            or stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
                        raise StateError("unsafe storage entry")
        else:
            raise StateError("unrecognized or unsafe storage entry")
    if present and name not in present:
        raise StateError("incomplete storage directory")
    return bool(present)


def _unreadable(exc):
    raise StateError("cannot inspect storage") from None


_FORMAT = 1
_APPLICATION = 0x47534D31
_IDENTITY = "CREATE TABLE storage_identity (version TEXT, location TEXT, owner TEXT)"


def _structure(db):
    return tuple(tuple(row) for row in db.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name"))


@lru_cache(maxsize=4)
def _structures(schema, prepare):
    with closing(sqlite3.connect(":memory:")) as model:
        model.executescript(schema)
        model.execute(_IDENTITY)
        if prepare:
            prepare(model)
        return {_structure(model)}


def _identity(db, path, shapes):
    if (db.execute("PRAGMA application_id").fetchone()[0] != _APPLICATION
            or db.execute("PRAGMA user_version").fetchone()[0] != _FORMAT
            or _structure(db) not in shapes):
        raise StateError("unsupported database format, no migration performed")
    rows = db.execute("SELECT version,location,owner FROM storage_identity LIMIT 2").fetchall()
    if len(rows) != 1:
        raise StateError("missing or ambiguous storage identity")
    version, location, owner = rows[0]
    if (version != __version__ or location != digest("storage", "", "", str(path))
            or not isinstance(owner, str) or len(owner) != 32):
        raise StateError("storage release or location changed")
    return owner


def _check_wal(path, base):
    """Reject format changes before SQLite can register a reader in shared memory.

    Format and identity are fixed at creation. No legitimate transaction changes
    them. This is a conservative veto, never a replay or a source of records.
    SQLite validates the actual transaction history on open.
    """
    page_size = base.execute("PRAGMA page_size").fetchone()[0]
    schema = base.execute("PRAGMA schema_version").fetchone()[0]
    identity_page = base.execute("SELECT rootpage FROM sqlite_master WHERE name='storage_identity'").fetchone()[0]
    try:
        file = path.with_name(path.name + "-wal").open("rb")
    except FileNotFoundError:
        return
    with file:
        header = file.read(32)
        if not header:
            return
        if (len(header) != 32 or header[:4] not in (b"7\x7f\x06\x82", b"7\x7f\x06\x83")
                or int.from_bytes(header[8:12], "big") != page_size):
            raise StateError("unsupported write-ahead log")
        # Walk complete frames of this generation, ignoring an incomplete tail.
        stop = os.fstat(file.fileno()).st_size
        while file.tell() + 24 + page_size <= stop:
            frame = file.read(24)
            if len(frame) < 24 or frame[8:16] != header[16:24]:
                break
            page = int.from_bytes(frame[:4], "big")
            if page == identity_page:
                raise StateError("storage identity cannot be changed")
            if page == 1:
                data = file.read(page_size)
                if (int.from_bytes(data[40:44], "big") != schema
                        or int.from_bytes(data[60:64], "big") != _FORMAT
                        or int.from_bytes(data[68:72], "big") != _APPLICATION):
                    raise StateError("unsupported database change")
            else:
                file.seek(page_size, os.SEEK_CUR)


def _inspect(path, shapes):
    if not _entries(path.parent, path.name):
        return None
    try:
        # Validate the original headers and identity without creating WAL files.
        uri = path.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri + "&immutable=1", uri=True)) as base:
            owner = _identity(base, path, shapes)
            _check_wal(path, base)
        return owner
    except sqlite3.Error:
        raise StateError("unreadable or incompatible database") from None


def _preflight(path, schema, prepare=None):
    _absolute(path.parent)
    if not path.parent.exists():
        return None
    if not path.parent.is_dir():
        raise StateError("expected a storage directory")
    with _guard(path.parent):
        return _inspect(path, _structures(schema, prepare))


def _open_store(path, schema, *, owner=None, prepare=None):
    """Recheck under the directory lock. A new identity must reach the main file before WAL."""
    root = _absolute(path.parent)
    if not root.exists():
        private_dir(root)
    elif not root.is_dir():
        raise StateError("expected a storage directory")
    shapes = _structures(schema, prepare)
    with _guard(root):
        existing = _inspect(path, shapes)
        if existing and owner is not None and existing != owner:
            raise StateError("project is bound to another state directory")
        owner = existing or owner or uuid.uuid4().hex
        if not existing:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=30,
                             isolation_level=None, check_same_thread=False)
        try:
            if not existing:
                db.executescript("BEGIN IMMEDIATE;\n" + schema)
                db.execute(_IDENTITY)
                db.execute("INSERT INTO storage_identity VALUES(?,?,?)",
                           (__version__, digest("storage", "", "", str(path)), owner))
                if prepare:
                    prepare(db)
                db.execute(f"PRAGMA application_id={_APPLICATION}")
                db.execute(f"PRAGMA user_version={_FORMAT}")
                db.execute("COMMIT")
            if _identity(db, path, shapes) != owner:
                raise StateError("storage identity changed during open")
            site_waits.enable_wal(db, timeout=30)
            db.execute("PRAGMA secure_delete=ON")
            db.execute("PRAGMA synchronous=FULL")
            return db, owner
        except BaseException:
            db.close()
            raise


@dataclass
class GroupState:
    local_until: float = 0.0        # our own rest; `release` may end it
    provider_until: float = 0.0     # what the site asked for; nothing here shortens it
    strikes: int = 0                # rests caused by content answers since the last good probe
    policy_strikes: int = 0         # rests caused by a robots lookup
    block_streak: int = 0
    needs_probe: bool = False       # the next request goes out alone
    dropped: bool = False           # the last rest was a drop: one more refusal drops it again
    batch: int = 0                  # goes up with every rest, so late answers can be told apart
    check_until: float = 0.0        # our own rest after a bot check, kept apart from every other one
    diagnostic_until: float = 0.0   # read from site_waits, never echoed by save()

    @property
    def rate_until(self) -> float:
        return max(self.local_until, self.provider_until, self.diagnostic_until)

    @property
    def until(self) -> float:
        return max(self.rate_until, self.check_until)


@dataclass(frozen=True)
class BotCheck:
    id: int
    group: str
    label: str
    kind: str                       # passive | interactive
    opened: float
    waiting: int
    state: str
    version: str | None = None
    job: str | None = None
    target: str | None = None
    evidence: Mapping = field(default_factory=dict)
    closed: float | None = None
    about: str | None = None        # page | lookup | deleted, or None when an older row does not say


@dataclass(frozen=True)
class Authority:
    """One cost confirmation. It allows one sum, for everybody who uses it, until it ends."""
    id: int
    ceiling: int                    # in millionths
    recorded: float
    expires: float
    group: str | None = None
    version: str | None = None
    subject: str | None = None      # which project, job and group, as a digest


@dataclass(frozen=True)
class Suspect:
    group: str
    label: str
    pages: int
    last: float
    evidence: Mapping


@dataclass(frozen=True)
class Correction:
    id: int
    check: int
    group: str
    job: str
    target: str
    reason: str
    reference: str
    recorded: float
    version: str
    state: str
    claimed: float | None
    result: str | None
    about: str = "page"
    previous: int | None = None


def _check(row) -> BotCheck:
    return BotCheck(*row[:10], json.loads(row[10] or "{}"), row[11], row[12] or ("page" if row[9] else None))


class SharedState:
    def __init__(self, directory: str | Path | None = None):
        self.directory = _absolute(state_dir() if directory is None else directory)
        self._lock = threading.RLock()
        self._db, self.owner = _open_store(self.directory / "state.sqlite", SCHEMA, prepare=site_waits.prepare)

    @staticmethod
    def inspect(directory: Path) -> str | None:
        return _preflight(directory / "state.sqlite", SCHEMA, prepare=site_waits.prepare)

    def close(self) -> None:
        self._db.close()

    def settle_files(self) -> None:
        """After a deletion: nothing of it stays in the journal either."""
        with self._lock:
            self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def lock_for(self, group: LimitGroup) -> Lock:
        return Lock(self.directory / "locks" / (digest("lock", "", "", group.id) + ".lock"))

    # ------------------------------------------------------------ groups

    def group(self, group_id: str) -> GroupState:
        with self._lock:
            row = self._db.execute(
                "SELECT local_until, provider_until, strikes, policy_strikes, block_streak, needs_probe, dropped, batch, check_until "
                "FROM groups WHERE id=?", (group_id,)).fetchone()
            wait = site_waits.diagnostic(self._db, group_id[5:]) if group_id.startswith("site:") else None
        state = GroupState() if row is None else GroupState(*row[:5], bool(row[5]), bool(row[6]), *row[7:])
        if wait:
            state.diagnostic_until = wait[1]
        return state

    def save(self, group: LimitGroup, s: GroupState) -> None:
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO groups (id, label, local_until, provider_until, strikes, policy_strikes, block_streak, "
                "needs_probe, dropped, batch, check_until) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (group.id, group.label, s.local_until, s.provider_until, s.strikes, s.policy_strikes, s.block_streak,
                 s.needs_probe, s.dropped, s.batch, s.check_until))

    def recover_site(self, site: str, now: float | None = None) -> tuple[float, float] | None:
        with self._lock:
            return site_waits.from_peer(self._db, site, "core", now)

    def mark_site_send(self, site: str, now: float, delay: float) -> None:
        with self._lock:
            site_waits.mark_unfinished(self._db, site, now, delay)

    def handoff_sites(self, times: dict[str, tuple[float, float]]) -> None:
        with self._lock:
            site_waits.handoff(self._db, "core", times)

    def pace(self, group_id: str) -> tuple[float, float] | None:
        """When the latest send of any run left, and the distance that was in force. Read and written only by
        whoever holds the lock of the group. An older version left nothing but its charges."""
        with self._lock:
            row = self._db.execute("SELECT at, delay FROM paces WHERE grp=?", (group_id,)).fetchone()
            if row is None:
                at = self._db.execute("SELECT MAX(at) FROM charges WHERE grp=?", (group_id,)).fetchone()[0]
                row = None if at is None else (at, 0.0)
        return row

    def keep_pace(self, group_id: str, at: float, delay: float) -> None:
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO paces (grp, at, delay) VALUES (?,?,?)", (group_id, at, delay))

    # ------------------------------------------------------------ bot checks

    def open_check(self, group: LimitGroup, kind: str, now: float, *, job: str | None = None, target: str | None = None,
                   evidence: Mapping | None = None, seen: str | None = None, about: str | None = None) -> int:
        """A new occurrence. It needs its own answer, whatever was answered before."""
        text, about = json.dumps(dict(evidence or {})), about or ("page" if target else None)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            number = self._db.execute(
                "INSERT INTO checks (grp, label, kind, opened, waiting, state, job, target, evidence, about) VALUES (?,?,?,?,0,'open',?,?,?,?)",
                (group.id, group.label, kind, now, job, target, text, about)).lastrowid
            self._db.execute("INSERT INTO observations (check_id, kind, at, job, target, evidence, about) VALUES (?,?,?,?,?,?,?)",
                             (number, seen or kind, now, job, target, text, about))
            self._db.execute("COMMIT")
            return number

    def add_observation(self, check: BotCheck, kind: str, now: float, *, job: str | None = None, target: str | None = None,
                        evidence: Mapping | None = None, about: str | None = None) -> None:
        """Another answer of the same incident. An interactive one makes a passive occurrence a question,
        about the target that asked; a passive one never takes a question back."""
        text, about = json.dumps(dict(evidence or {})), about or ("page" if target else None)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            self._db.execute("INSERT INTO observations (check_id, kind, at, job, target, evidence, about) VALUES (?,?,?,?,?,?,?)",
                             (check.id, kind, now, job, target, text, about))
            if kind == "interactive":
                self._db.execute("UPDATE checks SET kind='interactive', job=?, target=?, evidence=?, about=? WHERE id=? AND kind='passive'",
                                 (job, target, text, about, check.id))
            self._db.execute("COMMIT")

    def observations(self, check_id: int) -> list[tuple[str, str | None, dict]]:
        with self._lock:
            rows = self._db.execute("SELECT kind, target, evidence FROM observations WHERE check_id=? ORDER BY id", (check_id,)).fetchall()
        return [(kind, target, json.loads(evidence or "{}")) for kind, target, evidence in rows]

    def set_waiting(self, group_id: str, waiting: int) -> None:
        with self._lock:
            self._db.execute("UPDATE checks SET waiting=? WHERE id=(SELECT MAX(id) FROM checks WHERE grp=? AND closed IS NULL)", (waiting, group_id))

    def checks(self) -> list[BotCheck]:
        """The latest occurrence of every group that is still open."""
        with self._lock:
            rows = self._db.execute(f"SELECT {CHECK} FROM checks WHERE id IN (SELECT MAX(id) FROM checks WHERE closed IS NULL GROUP BY grp) "
                                    "ORDER BY id").fetchall()
        return [_check(row) for row in rows]

    def check_for(self, group_id: str) -> BotCheck | None:
        with self._lock:
            row = self._db.execute(f"SELECT {CHECK} FROM checks WHERE id=(SELECT MAX(id) FROM checks WHERE grp=? AND closed IS NULL)",
                                   (group_id,)).fetchone()
        return _check(row) if row else None

    def claim(self, check: BotCheck, version: str) -> bool:
        """Use an approval once. False when it was used, withdrawn, or given to another version."""
        if version != __version__:
            return False
        with self._lock:
            return self._db.execute(
                "UPDATE checks SET state='used' WHERE id=? AND state='approved' AND version=?",
                (check.id, version)).rowcount == 1

    def close_checks(self, group_id: str, by: str, now: float) -> None:
        """The site was seen to answer normally again. The answers that were given stay on record."""
        with self._lock:
            self._db.execute("UPDATE checks SET closed=?, closed_by=? WHERE grp=? AND closed IS NULL", (now, by, group_id))

    def close_lookup(self, check_id: int, now: float) -> bool:
        """The robots.txt that this occurrence was about can be read. True when nothing else holds the site.
        A page that showed a check, in the same incident or before, keeps its own occurrence."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            group, label, target, waiting = self._db.execute("SELECT grp, label, target, waiting FROM checks WHERE id=?", (check_id,)).fetchone()
            page = self._db.execute("SELECT kind, at, job, target, evidence FROM observations WHERE check_id=? AND COALESCE(about, 'page')='page' "
                                    "ORDER BY kind='interactive' DESC, id LIMIT 1", (check_id,)).fetchone()
            self._db.execute("UPDATE checks SET closed=?, closed_by='correction' WHERE grp=? AND closed IS NULL AND about='lookup' AND target=?",
                             (now, group, target))
            if page:
                number = self._db.execute("INSERT INTO checks (grp, label, kind, opened, waiting, state, job, target, evidence, about) "
                                          "VALUES (?,?,?,?,?,'open',?,?,?,'page')", (group, label, page[0], page[1], waiting, *page[2:])).lastrowid
                self._db.execute("INSERT INTO observations (check_id, kind, at, job, target, evidence, about) VALUES (?,?,?,?,?,?,'page')", (number, *page))
            free = self._db.execute("SELECT 1 FROM checks WHERE grp=? AND closed IS NULL", (group,)).fetchone() is None
            self._db.execute("COMMIT")
            return free

    # ------------------------------------------------------------ pages that are neither a check nor content

    def add_suspect(self, group: LimitGroup, mark: str, job: str, target: str, now: float, evidence: Mapping) -> int:
        """On how many different pages of the site this same screen was seen since the last good page."""
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO suspects (grp, label, mark, job, target, at, evidence) VALUES (?,?,?,?,?,?,?)",
                             (group.id, group.label, mark, job, target, now, json.dumps(dict(evidence))))
            return self._db.execute("SELECT COUNT(*) FROM suspects WHERE grp=? AND mark=?", (group.id, mark)).fetchone()[0]

    def suspects(self) -> list[Suspect]:
        with self._lock:
            rows = self._db.execute("SELECT grp, label, COUNT(*), MAX(at), evidence FROM suspects GROUP BY grp, mark ORDER BY label, MIN(at)").fetchall()
        return [Suspect(*row[:4], json.loads(row[4] or "{}")) for row in rows]

    def clear_suspects(self, group_id: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM suspects WHERE grp=?", (group_id,))

    # ------------------------------------------------------------ corrections (reading and using up)

    def corrections(self) -> list[Correction]:
        with self._lock:
            rows = self._db.execute(f"SELECT {CORRECTION} FROM corrections ORDER BY id").fetchall()
        return [Correction(*row) for row in rows]

    def corrections_of(self, check_id: int) -> list[Correction]:
        return [c for c in self.corrections() if c.check == check_id]

    def correction_for(self, check_id: int) -> Correction | None:
        """The latest one. The earlier ones settled nothing."""
        return next(iter(reversed(self.corrections_of(check_id))), None)

    def claim_correction(self, correction: Correction, now: float) -> bool:
        """Before the send, and only once: whoever gets True sends, and nobody does after a crash."""
        with self._lock:
            return self._db.execute("UPDATE corrections SET state='claimed', claimed=? WHERE id=? AND state='recorded' AND version=?",
                                    (now, correction.id, __version__)).rowcount == 1

    def finish_correction(self, correction_id: int, result: str) -> None:
        with self._lock:
            self._db.execute("UPDATE corrections SET state='finished', result=? WHERE id=? AND state='claimed'", (result, correction_id))

    # ------------------------------------------------------------ paid sends

    def charge(self, job: str, group_id: str, run: str, amount: int, now: float, authority: Authority | None = None) -> int | None:
        """On the disk before the send, so that a crash leaves it as one whose answer is unknown. None when
        the confirmation has not that much left. Everybody who uses it is counted in one step."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            number = None
            if authority is None or self._taken(authority.id) + amount <= authority.ceiling:
                number = self._db.execute("INSERT INTO charges (job, grp, run, amount, at, state, confirmation) VALUES (?,?,?,?,?,'reserved',?)",
                                          (job, group_id, run, amount, now, authority.id if authority else None)).lastrowid
            self._db.execute("COMMIT")
            return number

    def _taken(self, confirmation: int) -> int:
        return self._db.execute("SELECT COALESCE(SUM(amount), 0) FROM charges WHERE confirmation=?", (confirmation,)).fetchone()[0]

    def withdraw(self, charge: int) -> None:
        """Another limit stopped the send. Nothing went out, so nothing can have been charged."""
        with self._lock:
            self._db.execute("DELETE FROM charges WHERE id=? AND state='reserved'", (charge,))

    def cancel_unsent(self, charge: int, gid: str, previous: tuple[float, float] | None, correction: int | None) -> None:
        """Only the owner of the group may release a charge proven to precede the first request byte."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if not self._db.execute("DELETE FROM charges WHERE id=? AND grp=? AND state='reserved'", (charge, gid)).rowcount:
                    raise RuntimeError("no pending charge for this send")
                if previous is None:
                    self._db.execute("DELETE FROM paces WHERE grp=?", (gid,))
                else:
                    self.keep_pace(gid, *previous)
                if correction is not None:
                    self._db.execute("UPDATE corrections SET state='recorded', claimed=NULL "
                                     "WHERE id=? AND grp=? AND state='claimed'", (correction, gid))
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def bill(self, charge: int, certain: bool, now: float) -> None:
        """An uncertain one keeps its whole amount. From now on, not from the send: a confirmation that came
        in between did not know about it."""
        with self._lock:
            self._db.execute("UPDATE charges SET state=?, at=CASE WHEN ? THEN at ELSE ? END WHERE id=?",
                             ("settled" if certain else "uncertain", certain, now, charge))

    def adopt(self, job: str, group_id: str, run: str, amount: int, at: float) -> int:
        """An uncertain charge that an older version wrote only into its own storage folder."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            known = self._db.execute("SELECT id FROM charges WHERE run=? AND grp=? AND at=? AND state!='settled'", (run, group_id, at)).fetchone()
            number = known[0] if known else self._db.execute(
                "INSERT INTO charges (job, grp, run, amount, at, state) VALUES (?,?,?,?,?,'uncertain')", (job, group_id, run, amount, at)).lastrowid
            self._db.execute("COMMIT")
            return number

    def amounts(self, *, confirmation: int | None = None, run: str | None = None) -> dict[str, int]:
        """What a confirmation or a run has settled, reserved and uncertain, each charge in one of them."""
        column, value = ("confirmation", confirmation) if run is None else ("run", run)
        with self._lock:
            rows = dict(self._db.execute(f"SELECT state, SUM(amount) FROM charges WHERE {column}=? GROUP BY state", (value,)).fetchall())
        return {state: rows.get(state, 0) for state in ("settled", "reserved", "uncertain")}

    def open_charges(self) -> list[tuple]:
        """(id, group, amount, state, at, confirmation) of every charge whose answer is unknown."""
        with self._lock:
            return self._db.execute("SELECT id, grp, amount, state, at, confirmation FROM charges WHERE state!='settled' ORDER BY id").fetchall()

    def interrupted(self, run: str) -> None:
        """The process that sent these is gone. Nobody will hear their answers any more."""
        with self._lock:
            self._db.execute("UPDATE charges SET state='uncertain' WHERE run=? AND state='reserved'", (run,))

    def uncertain_since(self, job: str, group_id: str, run: str) -> float | None:
        """When the latest paid send of this job went out whose answer is unknown, from any storage folder.
        `run` is the one that asks: what it has in the air itself is not unknown yet."""
        with self._lock:
            return self._db.execute("SELECT MAX(at) FROM charges WHERE job=? AND grp=? AND (state='uncertain' OR (state='reserved' AND run!=?))",
                                    (job, group_id, run)).fetchone()[0]

    # ------------------------------------------------------------ confirmations (read only)

    def login_confirmed(self, site: str, account: str) -> bool:
        with self._lock:
            return self._db.execute("SELECT 1 FROM confirmations WHERE kind='login' AND subject=? AND version=?",
                                    (login_subject(site, account), __version__)).fetchone() is not None

    def latest_confirmation(self, project: str, job: str, group_id: str) -> Authority | None:
        """The one that counts, valid or not. It replaces every earlier one; their sums are never joined."""
        found = self.cost_confirmations(cost_subject(project, job, group_id))
        return found[-1] if found else None

    def cost_confirmation(self, project: str, job: str, group_id: str, now: float) -> Authority | None:
        latest = self.latest_confirmation(project, job, group_id)
        return latest if latest and latest.version == __version__ and latest.expires > now else None

    def cost_confirmations(self, subject: str | None = None) -> list[Authority]:
        with self._lock:
            rows = self._db.execute("SELECT id, ceiling, recorded, expires, grp, version, subject FROM confirmations WHERE kind='cost' "
                                    "AND (? IS NULL OR subject=?) ORDER BY id", (subject, subject)).fetchall()
        return [Authority(*row) for row in rows]

    # ------------------------------------------------------------ deletion

    def forget_group(self, group_id: str) -> int:
        """Remove a group that is itself the subject of a deletion request."""
        with self._lock:
            self._db.execute("DELETE FROM observations WHERE check_id IN (SELECT id FROM checks WHERE grp=?)", (group_id,))
            removed = 0
            if group_id.startswith("site:"):
                site_key = site_waits.key(group_id[5:])
                removed = self._db.execute("DELETE FROM site_waits WHERE site=?", (site_key,)).rowcount
                removed += self._db.execute("DELETE FROM site_handoffs WHERE site=?", (site_key,)).rowcount
            return removed + sum(self._db.execute(f"DELETE FROM {table} WHERE {column}=?", (group_id,)).rowcount
                                 for table, column in (("groups", "id"), ("checks", "grp"), ("corrections", "grp"), ("suspects", "grp"), ("paces", "grp")))

    def forget_targets(self, keys: set[str]) -> int:
        """A digest is in the scope of a deletion too. The rests and the questions of the site stay."""
        changed = 0
        with self._lock:
            for key in keys:
                for table in ("checks", "observations"):
                    changed += self._db.execute(f"UPDATE {table} SET target=NULL, about='deleted' WHERE target=?", (key,)).rowcount
                changed += self._db.execute("DELETE FROM suspects WHERE target=?", (key,)).rowcount
                changed += self._db.execute("UPDATE corrections SET target='', reason='removed', reference='removed', state='finished', "
                                            "result=COALESCE(result, 'target forgotten') WHERE target=?", (key,)).rowcount
        return changed

    def labels(self) -> dict[str, str]:
        with self._lock:
            rows = self._db.execute("SELECT id, label FROM groups UNION SELECT grp, label FROM checks").fetchall()
        return dict(rows)


def login_subject(site: str, account: str) -> str:
    return digest("login", "", "", site, account)


def cost_subject(project: str, job: str, group_id: str) -> str:
    return digest("cost", project, job, group_id)
