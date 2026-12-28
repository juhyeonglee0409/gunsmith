"""Verify an installed package on a loopback catalog without using source imports."""
from collections import Counter
from contextlib import closing
from importlib import metadata, util
from pathlib import Path
import argparse
import json
import os
import sqlite3
import subprocess
import sys
import sysconfig
import tempfile
import time


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def read(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def verify(root, version, engine):
    output, = (root / "project/output/catalog").glob("*.jsonl")
    rows = read(output)
    require(Counter(row["type"] for row in rows) ==
            dict(header=2, item=100, target=10, event=1, footer=1), "incorrect record types")
    headers = [row for row in rows if row["type"] == "header"]
    require([h["resumed"] for h in headers] == [False, True], "resume marker")
    require(all(h["core"] == version and h["engine"]["name"] == engine for h in headers), "wrong build")
    require(sum(r["type"] == "item" for r in rows[:rows.index(headers[1])]) == 60, "wrong checkpoint")
    items = [r for r in rows if r["type"] == "item"]
    expected = [{"id": f"sku-{i:03}", "name": f"Tile {i:03}"} for i in range(1, 101)]
    require([i["data"] for i in items] == expected, "missing, reordered or duplicated item")
    require(json.loads((root / "expected.json").read_bytes()) == [r["id"] for r in expected], "manifest")
    require({r["run"] for r in rows} == {output.stem}, "multiple run IDs")
    visits = read(root / "arrivals.jsonl")
    require([v["page"] for v in visits] == [1,2,3,4,5,6,7,7,8,9,10], "request sequence")
    gaps = [b["monotonic_ns"] - a["monotonic_ns"] for a, b in zip(visits, visits[1:])]
    require(min(gaps) >= 1_000_000_000, "early catalog request")
    require([rows[-1][k] for k in ("type","requests","pending","spent","stop")] ==
            ["footer",11,0,0,"drained"], "footer")
    for db in (root / "project/ledger.sqlite", root / "state/state.sqlite"):
        with closing(sqlite3.connect(db.as_uri()+"?mode=ro&immutable=1", uri=True)) as con:
            require(con.execute("PRAGMA integrity_check").fetchone() == ("ok",), "invalid store")
            if db.name == "ledger.sqlite":
                require(list(con.execute("SELECT requests,pages,spent,closed,stop FROM runs")) ==
                        [(11,10,0,1,"drained")], "run totals")
                require(sorted(con.execute("SELECT item,target FROM sources")) ==
                        sorted((i["key"],i["source"]) for i in items), "inconsistent ledger links")
                require(con.execute("SELECT count(*) FROM items").fetchone() == (100,), "row total")
                require(con.execute("SELECT count(*) FROM reservations").fetchone() == (0,), "reservation")
    return {"rows": len(items), "requests": len(visits), "min_gap_ns": min(gaps), "retry_ns": gaps[6],
            "pending": 0, "duplicates": 0, "missing": 0, "engine": engine}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--web", action="store_true")
    args = parser.parse_args()
    require(sys.flags.isolated and sys.prefix != sys.base_prefix, "use a clean virtual environment and -I")
    import gunsmith_core
    root = Path(sysconfig.get_path("purelib"))
    require(root.is_relative_to(Path(sys.prefix)) and
            Path(gunsmith_core.__file__) == root / "gunsmith_core/__init__.py", "wrong installation")
    version = metadata.version("gunsmith-core")
    require(version == gunsmith_core.__version__, "version mismatch")
    require((util.find_spec("scrapling") is not None) == args.web, "wrong environment")
    before = time.monotonic()
    with tempfile.TemporaryDirectory() as scratch:
        work = Path(scratch).resolve()
        data = work / "saved"
        env = dict(PATH=os.environ["PATH"], HOME=str(work), TMPDIR=str(work), NO_PROXY="*",
                   GUNSMITH_STATE_DIR=str(work / "old"), GUNSMITH_PUBLIC_STATE_DIR=str(work / "outside"))
        command = [sys.executable, "-IB", "-m", "gunsmith_core"]
        if not args.web:
            denied = subprocess.run(command + ["demo","--web"], env=env, cwd=work, capture_output=True, timeout=90)
            require(denied.returncode == 2 and b"No requests sent" in denied.stderr, "unexpected connector")
        demo = command + ["demo", *(["--web"] if args.web else []), "--keep", str(data)]
        subprocess.run(demo, cwd=work, env=env, check=True, timeout=240)
        result = verify(data, version, "scrapling" if args.web else "demo_fixture")
        require(not (work / "old").exists() and not (work / "outside").exists(), "unexpected state")
        result.update(version=version, seconds=round(time.monotonic()-before, 4))
        print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
