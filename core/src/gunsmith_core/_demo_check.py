"""Read back the demo's files and ledger without invoking Core recovery."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from . import __version__
from .keys import digest

ARRIVALS = [1, 2, 3, 4, 5, 6, 7, 7, 8, 9, 10]


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def _distinct(pairs: list) -> dict:
    obj = dict(pairs)
    _require(len(obj) == len(pairs), "repeated JSON key")
    return obj


def _invalid_number(_):
    raise ValueError("non-finite JSON number")


def _lines(path: Path) -> list[dict]:
    rows = []
    with path.open("rb") as f:
        for line in f:
            _require(line.endswith(b"\n"), "truncated JSON line")
            row = json.loads(line.decode("utf-8"), object_pairs_hook=_distinct, parse_constant=_invalid_number)
            _require(isinstance(row, dict), "invalid record")
            rows.append(row)
    return rows


def _requests(root: Path, complete: bool) -> list[dict]:
    log = _lines(root / "arrivals.jsonl")
    _require([row["page"] for row in log] == (ARRIVALS if complete else ARRIVALS[:7]), "unexpected page visits")
    last = -1
    for i, row in enumerate(log):
        tick = row["monotonic_ns"]
        _require(type(tick) is int and tick > last and type(row["page"]) is int
                 and row["held"] is (i == 6), "invalid arrival evidence")
        last = tick
    if complete:
        _require(log[7]["monotonic_ns"] - log[6]["monotonic_ns"] >= 1_000_000_000, "early retry")
    return log


def _ledger(root: Path, run: str, log: list, sources: dict, targets: list, complete: bool) -> dict:
    path = root / "project" / "ledger.sqlite"
    # While paused, committed transactions may still be in the worker's WAL.
    uri = path.resolve().as_uri() + "?mode=ro"
    if complete and not path.with_name("ledger.sqlite-wal").exists():
        uri += "&immutable=1"
    with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db:
        row, = db.execute("SELECT id, job, closed, stop, requests, pages, spent, opted_out FROM runs")
        job = digest("job", "demo", "catalog")
        _require(row == (run, job, int(complete), "drained" if complete else None, len(log), len(targets), 0, 0),
                 "unexpected ledger totals")
        items = db.execute("SELECT key, run, job FROM items").fetchall()
        _require(set(items) == {(key, run, job) for key in sources}, "item ledger mismatch")
        _require(set(db.execute("SELECT item, target FROM sources")) == set(sources.items()), "source ledger mismatch")
        visits = db.execute("SELECT key, state, outcome, sends FROM visits WHERE run=?", (run,)).fetchall()
        counts = Counter(row["page"] for row in log)
        pending = sum(state == "pending" for _, state, _, _ in visits)
        expected = {(key, "done", "ok", counts[n]) for n, key in enumerate(targets, 1)}
        if not complete:
            expected.remove((targets[-1], "done", "ok", 1))
            expected.add((targets[-1], "pending", None, 1))
        _require(set(visits) == expected, "visit ledger mismatch")
        _require(set(db.execute("SELECT key, completed FROM targets")) ==
                 {(key, int(state == "done")) for key, state, _, _ in visits}, "target ledger mismatch")
        return {"requests": row[4], "pages": row[5], "spent": row[6], "pending": pending, "stop": row[3]}


def _read(root: Path, complete: bool) -> dict:
    expected = json.loads((root / "expected.json").read_text("utf-8"))
    _require(expected == [f"sku-{n:03d}" for n in range(1, 101)], "invalid expected IDs")
    log = _requests(root, complete)
    path, = (root / "project" / "output").glob("*/*.jsonl")
    _require(path.parent.name == "catalog" and re.fullmatch(r"\d{8}T\d{6}Z-[a-f0-9]{8}", path.stem),
             "unexpected job or run")
    rows = _lines(path)
    run = path.stem
    _require(all(r["run"] == run for r in rows), "mixed runs")
    n_pages = 10 if complete else 6
    sequence = ["header"]
    for page in range(1, n_pages + 1):
        if page == 7:
            sequence.append("header")
        sequence.extend(["item"] * 10 + ["target"])
    if complete:
        sequence.extend(["event", "footer"])
    _require([r["type"] for r in rows] == sequence, "incomplete or unexpected output")
    headers = [r for r in rows if r["type"] == "header"]
    connector = headers[0]["connector"]
    engine = {"demo_fixture": "demo_fixture", "web_scrapling": "scrapling"}[connector]
    for i, h in enumerate(headers):
        _require(h["core"] == __version__ and h["v"] == 1 and h["project"] == "demo" and h["job"] == "catalog"
                 and h["resumed"] is bool(i) and h["connector"] == connector and h["engine"]["name"] == engine
                 and h["limits"]["requests"] == 11 and h["limits"]["pages"] == 10 and h["limits"]["spend"] == 0
                 and h["robots_txt_obey"] is False, "unexpected run header")
    base, suffix = rows[1]["source_url"].rsplit("/", 1)
    _require(re.fullmatch(r"http://127\.0\.0\.1:[1-9]\d{0,4}/catalog", base) and suffix == "1", "unexpected origin")
    keys = [digest("target", "demo", "catalog", f"{base}/{i}") for i in range(1, max(r["page"] for r in log) + 1)]
    refs = _lines(root / "project" / "targets.jsonl")
    _require([r["key"] for r in refs] == keys, "unexpected target references")
    for i, row in enumerate(refs):
        _require(row["ref"]["url"] == f"{base}/{i + 1}" and row["ref"]["role"] == ("list" if i else "seed"),
                 "unexpected target address")
    targets = [r for r in rows if r["type"] == "target"]
    for i, row in enumerate(targets):
        _require(row["key"] == keys[i] and row["source"]["url"] == f"{base}/{i + 1}"
                 and row["attempted"] is True and row["reason"] is None and row["evidence"]["status"] == 200
                 and row["state"] == "done" and row["outcome"] == "ok" and row["observed"]["rows"] == 10
                 and row["observed"]["new_items"] == 10, "unexpected target result")
    items = [r for r in rows if r["type"] == "item"]
    actual = [r["data"]["id"] for r in items]
    missing = set(expected).difference(actual)
    unexpected = set(actual).difference(expected)
    duplicates = len(actual) - len(set(actual))
    _require(not unexpected and not duplicates and actual == expected[:10 * n_pages], "invalid item IDs")
    sources = {}
    for i, row in enumerate(items):
        page = i // 10
        _require(row["data"] == {"id": expected[i], "name": f"Tile {i + 1:03d}"}
                 and row["key"] == digest("item", "demo", "catalog", expected[i])
                 and row["source"] == keys[page] and row["source_url"] == f"{base}/{page + 1}", "invalid item")
        sources[row["key"]] = row["source"]
    totals = _ledger(root, run, log, sources, keys, complete)
    result = totals | {"run": run, "engine": engine, "rows": len(items), "distinct": len(set(actual)),
                       "missing": len(missing), "unexpected": len(unexpected), "duplicates": duplicates}
    if complete:
        footer = rows[-1]
        _require(rows[-2]["event"] == "stop" and rows[-2]["reason"] == totals["stop"]
                 and all(footer[k] == v for k, v in totals.items()) and footer["job_items"] == len(items)
                 and footer["outcomes"] == {"ok": len(targets)}, "footer mismatch")
        repeats = [page for page, count in Counter(r["page"] for r in log).items() if count > 1]
        result.update(repeated_pages=repeats, retry_gap_ns=log[7]["monotonic_ns"] - log[6]["monotonic_ns"])
    return result


def verify(root: Path, *, complete: bool = True) -> dict:
    """Check this fixture only. A saved summary is never an input."""
    try:
        return _read(Path(root), complete)
    except (OSError, sqlite3.Error, LookupError, TypeError, AttributeError) as exc:
        raise ValueError("missing or unreadable demo evidence") from exc
