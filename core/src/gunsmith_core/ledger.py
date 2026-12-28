"""C3: what a project has done. Keys are digests; there is no payload and no URL in here."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from pathlib import Path

from .connector import JobError
from .state import _open_store, _preflight
from .keys import digest
from .outcomes import DONE, PENDING, SETTLED

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, job TEXT NOT NULL, closed INTEGER NOT NULL DEFAULT 0, stop TEXT,
    started REAL NOT NULL, elapsed REAL NOT NULL DEFAULT 0, waited REAL NOT NULL DEFAULT 0,
    requests INTEGER NOT NULL DEFAULT 0, pages INTEGER NOT NULL DEFAULT 0, spent INTEGER NOT NULL DEFAULT 0,
    opted_out INTEGER NOT NULL DEFAULT 0,
    limits TEXT NOT NULL, settings TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS targets (    -- one per target of a job, over all runs
    key TEXT PRIMARY KEY, job TEXT NOT NULL, revisit TEXT NOT NULL, completed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS visits (     -- one per target and run
    run TEXT NOT NULL, key TEXT NOT NULL, state TEXT NOT NULL, outcome TEXT, reason TEXT,
    sends INTEGER NOT NULL DEFAULT 0, paged INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (run, key)
);
CREATE TABLE IF NOT EXISTS children (parent TEXT NOT NULL, child TEXT NOT NULL, PRIMARY KEY (parent, child));
CREATE TABLE IF NOT EXISTS items (key TEXT PRIMARY KEY, job TEXT NOT NULL, run TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sources (item TEXT NOT NULL, target TEXT NOT NULL, PRIMARY KEY (item, target));
CREATE TABLE IF NOT EXISTS reservations (    -- paid sends only
    id INTEGER PRIMARY KEY, run TEXT NOT NULL, job TEXT NOT NULL, target TEXT, grp TEXT NOT NULL,
    amount INTEGER NOT NULL, state TEXT NOT NULL,    -- reserved | settled | uncertain
    at REAL NOT NULL,
    charge INTEGER                           -- the same money in the shared state, which decides about it
);
CREATE TABLE IF NOT EXISTS sequences (       -- a request that is not finished yet, so that a resumed run goes on counting
    run TEXT NOT NULL, key TEXT NOT NULL, tries INTEGER NOT NULL DEFAULT 0, not_before REAL NOT NULL DEFAULT 0,
    redirects INTEGER NOT NULL DEFAULT 0, hop INTEGER NOT NULL DEFAULT 0, last TEXT, PRIMARY KEY (run, key)
);
CREATE TABLE IF NOT EXISTS paces (           -- the latest send to each limit group, so that a resumed run goes on from there
    run TEXT NOT NULL, grp TEXT NOT NULL,    -- the group as a digest
    at REAL NOT NULL,                        -- by the wall clock, the only one that two processes share
    delay REAL NOT NULL,                     -- the distance that was in force
    asked REAL NOT NULL,                     -- the part of it that robots.txt asked for
    looked INTEGER NOT NULL DEFAULT 0,       -- that send was the run's one look at a site with an open passive check
    PRIMARY KEY (run, grp)
);
CREATE INDEX IF NOT EXISTS visits_state ON visits (run, state);
CREATE INDEX IF NOT EXISTS targets_job ON targets (job, completed);
"""


def _pools_indexed(db: sqlite3.Connection) -> bool:
    return db.execute("SELECT count(*) FROM sqlite_master WHERE "
                      "(type='table' AND name='pool_usage') OR "
                      "(type='trigger' AND name IN ('pool_open','pool_change'))").fetchone()[0] == 3


def _index_pools(db: sqlite3.Connection) -> None:
    """Build once under BEGIN IMMEDIATE. Runs keep their original grant and are never pruned.

    Keep deltas in the same transaction as the run, even for an older writer.
    Only the first upgrade (or a missing index component) reads historical runs.
    """
    if _pools_indexed(db):
        return
    db.execute("""CREATE TABLE IF NOT EXISTS pool_usage (
        key TEXT PRIMARY KEY, sample_run TEXT NOT NULL,
        requests INTEGER NOT NULL CHECK(requests >= 0), pages INTEGER NOT NULL CHECK(pages >= 0)
    )""")
    db.execute("DELETE FROM pool_usage")
    db.execute("""INSERT INTO pool_usage
        SELECT json_extract(settings, '$.request_pool.key'), MIN(id), SUM(requests), SUM(pages)
        FROM runs WHERE json_extract(settings, '$.request_pool.key') IS NOT NULL GROUP BY 1""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS pool_open AFTER INSERT ON runs
        WHEN json_extract(NEW.settings, '$.request_pool.key') IS NOT NULL BEGIN
            INSERT INTO pool_usage VALUES
                (json_extract(NEW.settings, '$.request_pool.key'), NEW.id, NEW.requests, NEW.pages)
            ON CONFLICT(key) DO UPDATE SET
                requests=requests+excluded.requests, pages=pages+excluded.pages;
        END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS pool_change AFTER UPDATE OF requests,pages ON runs
        WHEN json_extract(NEW.settings, '$.request_pool.key') IS NOT NULL BEGIN
            UPDATE pool_usage SET requests=requests+(NEW.requests-OLD.requests),
                                   pages=pages+(NEW.pages-OLD.pages)
            WHERE key=json_extract(NEW.settings, '$.request_pool.key');
            SELECT RAISE(ABORT, 'missing pool balance') WHERE changes() != 1;
        END""")


def _pace(group: str) -> str:
    return digest("pace", "", "", group)


class Ledger:
    def __init__(self, path: str | Path, *, owner: str | None = None):
        self._lock = threading.RLock()
        self._db, self.owner = _open_store(Path(path), SCHEMA, owner=owner, prepare=_index_pools)
        self._db.row_factory = sqlite3.Row

    @staticmethod
    def inspect(path: Path) -> str | None:
        return _preflight(path, SCHEMA, prepare=_index_pools)

    def close(self) -> None:
        self._db.close()

    def settle_files(self) -> None:
        """After a deletion: nothing of it stays in the journal either."""
        with self._lock:
            self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    @contextmanager
    def transaction(self):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _all(self, sql: str, args=()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def _one(self, sql: str, args=()) -> sqlite3.Row | None:
        with self._lock:
            return self._db.execute(sql, args).fetchone()

    # ------------------------------------------------------------ runs

    def open_run(self, run: str, job: str, now: float, limits: dict, settings: dict) -> None:
        with self.transaction() as db:
            pool = settings.get("request_pool")
            if pool is not None:
                _index_pools(db)
                first = db.execute("SELECT settings FROM pool_usage JOIN runs ON id=sample_run WHERE key=?",
                                   (pool["key"],)).fetchone()
                if first and json.loads(first["settings"])["request_pool"] != pool:
                    raise JobError("job_changed", "shared grant terms changed")
            db.execute("INSERT INTO runs (id, job, started, limits, settings) VALUES (?,?,?,?,?)",
                       (run, job, now, json.dumps(limits), json.dumps(settings)))

    def reopen_run(self, run: str) -> None:
        with self.transaction() as db:
            db.execute("UPDATE runs SET closed=0, stop=NULL WHERE id=?", (run,))

    def run(self, run: str) -> dict | None:
        row = self._one("SELECT * FROM runs WHERE id=?", (run,))
        if row is None:
            return None
        return dict(row) | {"limits": json.loads(row["limits"]), "settings": json.loads(row["settings"])}

    def close_run(self, run: str, stop: str) -> None:
        with self.transaction() as db:
            db.execute("UPDATE runs SET closed=1, stop=? WHERE id=?", (stop, run))

    def add_time(self, run: str, elapsed: float, waited: float) -> None:
        """Set the time used so far. A resumed run goes on from here."""
        with self.transaction() as db:
            db.execute("UPDATE runs SET elapsed=MAX(elapsed,?), waited=MAX(waited,?) WHERE id=?", (elapsed, waited, run))

    # ------------------------------------------------------------ targets

    def register(self, run: str, job: str, targets: Iterable[tuple[str, str]], parent: str | None = None) -> list[str]:
        """Add (key, revisit) pairs to the run. Returns the keys that this run still has to visit and did
        not know yet: a finished `once` target is skipped, a known one only gains the association."""
        fresh = []
        with self.transaction() as db:
            for key, revisit in targets:
                db.execute("INSERT INTO targets (key, job, revisit) VALUES (?,?,?) "
                           "ON CONFLICT (key) DO UPDATE SET revisit=excluded.revisit", (key, job, revisit))
                if parent is not None:
                    db.execute("INSERT OR IGNORE INTO children VALUES (?,?)", (parent, key))
                done = db.execute("SELECT completed FROM targets WHERE key=?", (key,)).fetchone()[0]
                if done and revisit == "once":
                    continue
                if db.execute("INSERT OR IGNORE INTO visits (run, key, state) VALUES (?,?,?)", (run, key, PENDING)).rowcount:
                    fresh.append(key)
        return fresh

    def fruitless(self, job: str) -> dict[str, int]:
        """The targets that were answered, but not with what was asked for, and in how many runs."""
        return dict(self._all("SELECT key, COUNT(*) FROM visits JOIN targets USING (key) WHERE job=? AND outcome IN ('not_verifiable', 'failed') GROUP BY key", (job,)))

    def unfinished(self, job: str) -> list[str]:
        """`once` targets that no run has finished, in the order they were found."""
        return [r[0] for r in self._all("SELECT key FROM targets WHERE job=? AND revisit='once' AND completed=0 ORDER BY rowid", (job,))]

    @staticmethod
    def unfinished_in(path: str | Path, job: str) -> set[str]:
        """What a job of another project folder has not finished, read without opening the project."""
        if not Path(path).exists():
            return set()
        db = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=30)
        try:
            return {row[0] for row in db.execute("SELECT key FROM targets WHERE job=? AND completed=0", (job,))}
        finally:
            db.close()

    def to_visit(self, run: str) -> list[sqlite3.Row]:
        """What a resumed run still has to do, including targets that only a rate limit refused."""
        return self._all("SELECT key, outcome FROM visits WHERE run=? AND (state=? OR (outcome='blocked' AND reason='rate_limited')) "
                         "ORDER BY rowid", (run, PENDING))

    def visit(self, run: str, key: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM visits WHERE run=? AND key=?", (run, key))

    def outstanding(self, run: str, key: str) -> bool:
        """Is this target still to be fetched? Not when it was deleted, or finished by a run beside this one."""
        return self._one("SELECT 1 FROM visits JOIN targets USING (key) WHERE run=? AND key=? AND (outcome IS NULL OR outcome NOT IN ('ok', 'absent')) "
                         "AND (revisit='every_run' OR completed=0)", (run, key)) is not None

    def pending(self, run: str) -> list[sqlite3.Row]:
        return self._all("SELECT key, sends, reason FROM visits WHERE run=? AND state=? ORDER BY rowid", (run, PENDING))

    def explain(self, run: str, reasons: Iterable[tuple[str, str]]) -> None:
        """Why pending targets wait."""
        with self.transaction() as db:
            db.executemany("UPDATE visits SET reason=? WHERE run=? AND key=? AND state='pending'",
                           [(reason, run, key) for key, reason in reasons])

    def counts(self, run: str) -> dict[str, int]:
        return {r[0]: r[1] for r in self._all(
            "SELECT COALESCE(outcome, state), COUNT(*) FROM visits WHERE run=? GROUP BY 1", (run,))}

    def settle(self, run: str, job: str, key: str, outcome: str, reason: str | None, items: Iterable[str] = ()) -> None:
        """Finish a target. Its items and children must already be durable in the project output."""
        with self.transaction() as db:
            self._add_items(db, run, job, ((item, key) for item in items))
            db.execute("DELETE FROM sequences WHERE run=? AND key=?", (run, key))
            db.execute("UPDATE visits SET state=?, outcome=?, reason=? WHERE run=? AND key=?", (DONE, outcome, reason, run, key))
            if outcome in SETTLED:
                db.execute("UPDATE targets SET completed=1 WHERE key=?", (key,))

    def opt_out(self, run: str, key: str, count: bool) -> None:
        """An opted-out target leaves a number behind and nothing else."""
        with self.transaction() as db:
            self._forget(db, {key}, set())
            db.execute("UPDATE runs SET opted_out=opted_out+? WHERE id=?", (int(count), run))

    # ------------------------------------------------------------ items

    @staticmethod
    def _add_items(db, run: str, job: str, pairs: Iterable[tuple[str, str | None]]) -> int:
        added = 0
        for item, source in pairs:
            added += db.execute("INSERT OR IGNORE INTO items VALUES (?,?,?)", (item, job, run)).rowcount
            if source is not None:
                db.execute("INSERT OR IGNORE INTO sources VALUES (?,?)", (item, source))
        return added

    def recover_items(self, run: str, job: str, pairs: Iterable[tuple[str, str | None]]) -> int:
        """Items found in the project output that a crash kept out of the ledger."""
        with self.transaction() as db:
            return self._add_items(db, run, job, pairs)

    def has_item(self, key: str) -> bool:
        return self._one("SELECT 1 FROM items WHERE key=?", (key,)) is not None

    def has_source(self, item: str, target: str) -> bool:
        return self._one("SELECT 1 FROM sources WHERE item=? AND target=?", (item, target)) is not None

    def item_count(self, job: str) -> int:
        return self._one("SELECT COUNT(*) FROM items WHERE job=?", (job,))[0]

    # ------------------------------------------------------------ unfinished requests

    def sequence(self, run: str, key: str) -> dict:
        row = self._one("SELECT tries, not_before, redirects, hop, last FROM sequences WHERE run=? AND key=?", (run, key))
        return dict(row) if row else {"tries": 0, "not_before": 0.0, "redirects": 0, "hop": 0, "last": None}

    def save_sequence(self, run: str, key: str, *, tries: int, not_before: float = 0.0, redirects: int = 0, hop: int = 0,
                      last: str | None = None) -> None:
        with self.transaction() as db:
            db.execute("INSERT OR REPLACE INTO sequences (run, key, tries, not_before, redirects, hop, last) VALUES (?,?,?,?,?,?,?)",
                       (run, key, tries, not_before, redirects, hop, last))

    def moved_on(self, key: str) -> dict | None:
        """Where the latest redirect led that no run has followed to its end."""
        row = self._one("SELECT redirects, hop FROM sequences WHERE key=? AND hop>0 ORDER BY rowid DESC LIMIT 1", (key,))
        return dict(row) if row else None

    def end_sequence(self, run: str, key: str) -> None:
        with self.transaction() as db:
            db.execute("DELETE FROM sequences WHERE run=? AND key=?", (run, key))

    # ------------------------------------------------------------ budgets

    @staticmethod
    def _pool_totals(db, pool: dict) -> tuple[int, int]:
        # Include unfinished runs. An interrupted reservation still counts.
        row = db.execute("SELECT requests, pages FROM pool_usage WHERE key=?", (pool["key"],)).fetchone()
        if row is None:
            raise RuntimeError("missing pool balance")
        return row[0], row[1]

    def shared_usage(self, run: str) -> dict | None:
        """Current snapshot across this run's grant. Only reserve() can authorize a send."""
        with self._lock:
            row = self.run(run)
            pool = row and row["settings"].get("request_pool")
            if pool is None:
                return None
            if not _pools_indexed(self._db):  # a snapshot can be the first use after an upgrade
                with self.transaction() as db:
                    _index_pools(db)
            requests, pages = self._pool_totals(self._db, pool)
            return {"requests": requests, "remaining_requests": pool["requests"] - requests,
                    "pages": pages, "remaining_pages": pool["pages"] - pages}

    def reserve(self, run: str, job: str, target: str | None, group: str, *, page: bool, cost: int,
                limits: dict, now: float, sequence: str | None = None, charge: int | None = None,
                delay: float = 0.0, asked: float = 0.0, looked: bool = False,
                before_reserve: Callable[[], None] | None = None) -> str | tuple[int | None]:
        """Take one request, and a page and money where they apply, or say which limit is reached.
        One transaction, so two callers cannot take the same last unit. The time of the send is kept with it."""
        with self.transaction() as db:
            used = db.execute("SELECT requests, pages, spent, settings FROM runs WHERE id=?", (run,)).fetchone()
            if used["requests"] >= limits["requests"]:
                return "request_limit"
            visit = db.execute("SELECT paged FROM visits WHERE run=? AND key=?", (run, target)).fetchone() if page else None
            new_page = page and not (visit and visit["paged"])
            if new_page and used["pages"] >= limits["pages"]:
                return "page_limit"
            pool = json.loads(used["settings"]).get("request_pool")
            if pool is not None:
                _index_pools(db)  # a resumed run may predate the index
                requests, pages = self._pool_totals(db, pool)
                if requests >= pool["requests"]:
                    return "request_limit"
                if new_page and pages >= pool["pages"]:
                    return "page_limit"
            if cost and used["spent"] + cost > (limits["spend"] or 0):
                return "spend_limit"
            # Persist the site marker only after all limits pass. If the write fails
            # there is no permit, request count or page charge to undo.
            if before_reserve is not None:
                before_reserve()
            db.execute("UPDATE runs SET requests=requests+1, pages=pages+?, spent=spent+? WHERE id=?", (int(new_page), cost, run))
            if target is not None:
                db.execute("UPDATE visits SET sends=sends+1, paged=MAX(paged,?) WHERE run=? AND key=?", (int(page), run, target))
            if sequence is not None:
                db.execute("INSERT INTO sequences (run, key, tries) VALUES (?,?,1) ON CONFLICT (run, key) DO UPDATE SET tries=tries+1",
                           (run, sequence))
            db.execute("INSERT OR REPLACE INTO paces (run, grp, at, delay, asked, looked) VALUES (?,?,?,?,?,?)",
                       (run, _pace(group), now, delay, asked, looked))
            reservation = None
            if cost:
                reservation = db.execute(
                    "INSERT INTO reservations (run, job, target, grp, amount, state, at, charge) VALUES (?,?,?,?,?,'reserved',?,?)",
                    (run, job, target, group, cost, now, charge)).lastrowid
            return (reservation,)

    def reservation_absent(self, run: str, charge: int, group: str) -> bool:
        """A still-open transaction cannot prove that a reservation was rolled back."""
        with self._lock:
            if self._db.in_transaction:
                return False
            row = self._db.execute(
                "SELECT 1 FROM reservations WHERE run=? AND charge=? AND grp=?", (run, charge, group)
            ).fetchone()
            return row is None

    def pace(self, run: str, group: str) -> sqlite3.Row | None:
        return self._one("SELECT at, delay, asked, looked FROM paces WHERE run=? AND grp=?", (run, _pace(group)))

    def cancel_unsent(self, run: str, reservation: int, charge: int, *, page_added: bool,
                      sequence: str | None, previous_pace: tuple | None) -> None:
        """Reverse exactly one reservation while the run and the group are still locked."""
        with self.transaction() as db:
            row = db.execute("SELECT amount, target, grp FROM reservations "
                             "WHERE run=? AND id=? AND charge=? AND state='reserved'", (run, reservation, charge)).fetchone()
            if row is None:
                raise RuntimeError("no pending reservation for this send")
            db.execute("DELETE FROM reservations WHERE id=?", (reservation,))
            db.execute("UPDATE runs SET requests=requests-1, pages=pages-?, spent=spent-? WHERE id=?",
                       (int(page_added), row["amount"], run))
            if row["target"] is not None:
                db.execute("UPDATE visits SET sends=sends-1, paged=paged-? WHERE run=? AND key=?",
                           (int(page_added), run, row["target"]))
            if sequence is not None:
                db.execute("UPDATE sequences SET tries=tries-1 WHERE run=? AND key=?", (run, sequence))
            group = _pace(row["grp"])
            if previous_pace is None:
                db.execute("DELETE FROM paces WHERE run=? AND grp=?", (run, group))
            else:
                db.execute("UPDATE paces SET at=?, delay=?, asked=?, looked=? WHERE run=? AND grp=?",
                           (*previous_pace, run, group))

    def observed_at(self, run: str, group: str, at: float) -> None:
        """Anchor a resumed site's positive delay to the transport outcome, including timeouts."""
        with self.transaction() as db:
            db.execute("UPDATE paces SET at=? WHERE run=? AND grp=?", (at, run, _pace(group)))

    def slow_down(self, run: str, group: str, seconds: float) -> None:
        """A longer distance, which counts from the latest send on."""
        with self.transaction() as db:
            db.execute("UPDATE paces SET delay=MAX(delay,?), asked=MAX(asked,?) WHERE run=? AND grp=?", (seconds, seconds, run, _pace(group)))

    def bill(self, reservation: int | None, certain: bool) -> None:
        if reservation is not None:
            with self.transaction() as db:
                db.execute("UPDATE reservations SET state=? WHERE id=?", ("settled" if certain else "uncertain", reservation))

    def interrupted(self, run: str) -> None:
        """The process that sent these is gone. Nobody will hear their answers any more."""
        with self.transaction() as db:
            db.execute("UPDATE reservations SET state='uncertain' WHERE run=? AND state='reserved'", (run,))

    def only_here(self, job: str) -> list[sqlite3.Row]:
        """Uncertain charges of older versions, which no other storage folder knows about."""
        return self._all("SELECT id, run, grp, amount, at FROM reservations WHERE job=? AND charge IS NULL AND state!='settled'", (job,))

    def link(self, reservation: int, charge: int) -> None:
        with self.transaction() as db:
            db.execute("UPDATE reservations SET charge=? WHERE id=?", (charge, reservation))

    # ------------------------------------------------------------ deletion

    @staticmethod
    def _forget(db, targets: set[str], items: set[str]) -> int:
        removed = 0
        for key in targets:
            for table, column in (("targets", "key"), ("visits", "key"), ("children", "parent"), ("children", "child"), ("sources", "target"), ("sequences", "key")):
                removed += db.execute(f"DELETE FROM {table} WHERE {column}=?", (key,)).rowcount
            db.execute("UPDATE reservations SET target=NULL WHERE target=?", (key,))    # the money stays counted
        for key in items:
            for table, column in (("items", "key"), ("sources", "item")):
                removed += db.execute(f"DELETE FROM {table} WHERE {column}=?", (key,)).rowcount
        return removed

    def forget_group(self, group: str) -> int:
        """A site that is itself the subject of a deletion request."""
        with self.transaction() as db:
            return db.execute("DELETE FROM paces WHERE grp=?", (_pace(group),)).rowcount

    def forget(self, targets: set[str], items: set[str]) -> int:
        with self.transaction() as db:
            return self._forget(db, targets, items)
