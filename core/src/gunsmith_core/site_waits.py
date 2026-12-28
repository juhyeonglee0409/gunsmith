"""Provider deadlines and durable site handoffs within one shared state directory."""

from __future__ import annotations

import hashlib
import re
import sqlite3
import time

Wait = tuple[int | None, float, str, str]  # HTTP status when known, deadline, source, phase
_SCHEMA = """CREATE TABLE IF NOT EXISTS site_waits (
    site TEXT NOT NULL, status INTEGER NOT NULL, until REAL NOT NULL,
    source TEXT NOT NULL, phase TEXT NOT NULL, PRIMARY KEY(site, source))"""


def enable_wal(db: sqlite3.Connection, timeout: float) -> None:
    """SQLite can return BUSY immediately when two first opens upgrade a read lock."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise sqlite3.OperationalError("site state requires WAL")
            return
        except sqlite3.OperationalError as exc:
            # Python 3.10 has no sqlite_errorcode. Only retry this local mode switch.
            code = getattr(exc, "sqlite_errorname", None)
            busy = code == "SQLITE_BUSY" if code else str(exc) == "database is locked"
            if not busy or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def key(site: str) -> str:
    """Return a digest of the normalized site label, including any non-default port."""
    return hashlib.sha256(site.encode("ascii")).hexdigest()


def record(db: sqlite3.Connection, digest: str, status: int, until: float, source: str, phase: str) -> None:
    # A longer fallback may end early. Keep the provider time independently.
    if not (isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest)
            and status in (429, 503) and isinstance(until, (float, int)) and 0 <= until <= 253_402_214_400
            and source in ("retry_after", "default")
            and isinstance(phase, str) and re.fullmatch("[a-zA-Z0-9_-]{1,64}", phase)):
        raise sqlite3.DatabaseError("invalid diagnostic site wait")
    db.execute("""INSERT INTO site_waits(site,status,until,source,phase) VALUES(?,?,?,?,?)
                  ON CONFLICT(site,source) DO UPDATE SET status=excluded.status,
                  until=excluded.until, phase=excluded.phase WHERE excluded.until > site_waits.until""",
               (digest, status, until, source, phase))


def prepare(db: sqlite3.Connection) -> None:
    """Initialize a new store. No other directory or database is consulted."""
    db.execute(_SCHEMA)
    db.execute("CREATE TABLE IF NOT EXISTS site_handoffs (site TEXT PRIMARY KEY, caller TEXT NOT NULL, "
               "at REAL NOT NULL, delay REAL NOT NULL)")


def mark_unfinished(db: sqlite3.Connection, site: str, at: float, delay: float) -> None:
    """Commit before dispatch. The owner keeps this marker until a clean handoff."""
    db.execute("INSERT OR REPLACE INTO site_handoffs(site,caller,at,delay) VALUES(?,'unfinished',?,?)",
               (key(site), at, delay))


def from_peer(db: sqlite3.Connection, site: str, caller: str,
              now: float | None = None) -> tuple[float, float] | None:
    """Only the new lock owner supplies now. A read-only inspection cannot start recovery."""
    digest = key(site)
    row = db.execute("SELECT caller,at,delay FROM site_handoffs WHERE site=? AND caller!=?",
                     (digest, caller)).fetchone()
    if row is None:
        return None
    previous, at, delay = row
    if previous == "unfinished" and now is not None:
        # Admission could have preceded the actual send by an arbitrary interval.
        # Acquiring the file lock establishes an upper bound. Persist it once so
        # even a reader that runs out of time leaves the remaining wait intact.
        db.execute("UPDATE site_handoffs SET caller='recovered',at=? WHERE site=?", (now, digest))
        at = now
    return at, delay


def handoff(db: sqlite3.Connection, caller: str, times: dict[str, tuple[float, float]]) -> None:
    """Record only groups used, while their file locks still exclude a new owner."""
    if not times:
        return
    db.execute("BEGIN IMMEDIATE")
    try:
        db.executemany("INSERT OR REPLACE INTO site_handoffs(site,caller,at,delay) VALUES(?,?,?,?)",
                       ((key(site), caller, at, delay) for site, (at, delay) in times.items()))
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise


def diagnostic(db: sqlite3.Connection, site: str) -> Wait | None:
    return db.execute("SELECT status,until,source,phase FROM site_waits WHERE site=? "
                      "ORDER BY until DESC,source DESC LIMIT 1", (key(site),)).fetchone()


def effective(db: sqlite3.Connection, site: str, now: float) -> Wait | None:
    """A diagnostic wait may predate its group. The group stores no HTTP status."""
    best = diagnostic(db, site)
    if best and best[1] <= now:
        db.execute("DELETE FROM site_waits WHERE site=? AND until<=?", (key(site), now))
        best = diagnostic(db, site)  # a concurrent writer may have extended it
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='groups'").fetchone():
        row = db.execute("SELECT local_until,provider_until FROM groups WHERE id=?", ("site:" + site,)).fetchone()
        if row:
            local, provider = row
            if max(local, provider) > (best[1] if best else 0):
                return None, max(local, provider), "core_provider" if provider >= local else "core_local", "core"
    return best
