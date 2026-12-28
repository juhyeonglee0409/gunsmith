# Gunsmith Core

**Stop a job on page seven. Recover it. Check every saved ID.**

Gunsmith Core is a Python library for jobs with explicit request limits,
local progress tracking and resumable output. The included catalog demo
lets you check recovery without a login, a remote site or a browser.

| Stage | What to look for |
|---|---|
| Worker interrupted | Six pages saved, 60 rows on disk and one request in flight |
| Worker restarted | Page seven requested again, then pages eight to ten |
| Output checked | 11 requests, 100 unique IDs, zero missing or duplicate rows |

**0.2.0a4 · Source alpha** &nbsp; [Try the demo](#try-the-source-checkout) ·
[Explore the roadmap](ROADMAP.md) ·
[Share your first run](https://github.com/juhyeonglee0409/gunsmith/issues/1)

## Where to start

Use **macOS on Apple silicon** with CPython 3.12, 3.13 or 3.14 for the
verified alpha path. Start with the base install. It needs SQLite, file
locking, process signals and a local loopback connection. Its runtime
uses only the Python standard library. Installation may download build tools.

Linux x86-64 is experimental. The optional web connector is experimental
on every platform. See [verification and limits](docs/verification.md) for
the checks completed on each platform.

## Try the source checkout

From the repository root, use a fresh directory. Keep the same shell for
the commands that follow.

Run `python3 --version` first. Continue only with CPython 3.12, 3.13 or
3.14. If your default is older, select a supported interpreter before
creating either environment. For example, if `python3.12 --version` shows
3.12, use `python3.12` in place of `python3` in **both** `venv` commands,
including the one after `deactivate`. Keep `python` after activation.

```sh
ROOT="$(pwd -P)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/gunsmith.XXXXXXXX")"
cd -P "$WORK"
WORK="$PWD"
python3 -m venv .venv
. .venv/bin/activate
python -m pip install "$ROOT/core"
gunsmith --version
python -m gunsmith_core demo --help
python -m gunsmith_core demo --keep "$PWD/evidence"
```

Expect `gunsmith 0.2.0a4`. The local server holds the seventh response
while the demo stops and replaces its worker. At that instant one pending
target represents a gap of 40 IDs. The remaining pages still need to be
discovered. Check the final line.

```text
Verified: 100 distinct IDs, 0 missing, 0 unexpected, 0 duplicate rows, 0 pending targets, 0 spent.
```

## Check the files yourself

Run this from the same directory. This comparison uses the saved item rows,
the known input sequence and the server log. It catches a duplicate replacing
a missing ID even when the row count looks right.

```sh
python - <<'PY'
import json
from pathlib import Path

root = Path("evidence")
output, = (root / "project/output/catalog").glob("*.jsonl")
rows = [json.loads(line) for line in output.read_text().splitlines()]
ids = [row["data"]["id"] for row in rows if row["type"] == "item"]
expected = json.loads((root / "expected.json").read_text())
log = [json.loads(line) for line in (root / "arrivals.jsonl").read_text().splitlines()]
if sorted(ids) != sorted(expected) or sorted(ids) != [f"sku-{i:03}" for i in range(1, 101)]:
    raise SystemExit("Check missing, unexpected or duplicate IDs")
if [r["page"] for r in log] != [1, 2, 3, 4, 5, 6, 7, 7, 8, 9, 10]:
    raise SystemExit("Check arrivals")
if log[7]["monotonic_ns"] - log[6]["monotonic_ns"] < 1_000_000_000:
    raise SystemExit("Check restart delay")
end = rows[-1]
if (end["type"], end["stop"], end["pending"], end["requests"], end["spent"]) != ("footer", "drained", 0, 11, 0):
    raise SystemExit("Check final report")
print(len(set(ids)), "unique IDs,", len(log), "requests,", end["pending"], "pending")
PY
```

Expected output is `100 unique IDs, 11 requests, 0 pending`. Page seven receives
two real requests. Recovery cannot guarantee that a remote action would happen only once.

## Experimental web connector

The demo allows 30 seconds to load the web connector in a fresh process.
Slow emulators with an empty Python bytecode cache can hit this limit
before the first request. Use a standard pip installation with bytecode
compilation enabled.

To run the same fixture over Scrapling, use a separate virtual environment.
Installing the web extra brings browser-related Python packages. The example
uses HTTP and needs no browser executable.

```sh
deactivate
python3 -m venv "$WORK/web-env"
. "$WORK/web-env/bin/activate"
python -m pip install "$ROOT/core[web]"
python -m gunsmith_core demo --web --keep "$PWD/web-evidence"
```

Repeat the ID check with `web-evidence` in place of `evidence`.
Try changing a row in the [editable catalog](docs/catalog.md). The guide
also shows why a missing field and a verified empty result need different
handling. For a job in your own application, read [recovery](docs/recovery.md)
before resuming it.

## Limits and cleanup

- Restrict collection to data you may access. Set the scope and request
  budget before dispatch. Robots checks are opt-in.
- A repeated request may repeat a remote action. Use read-only, repeatable
  inputs. No cross-host coordination or cross-version migration is promised.
- Omit `--keep` for automatic cleanup. Each saved run needs a new absolute
  destination without symlinks. Close workers first and remove only your
  disposable directory when finished. Treat raw results as sensitive.

## How Core fits into Gunsmith

**Your job → Core → your own output.** You can supply a job directly,
resume it and check the result against an independent list of IDs.
Core runs on its own. It is the only component available here today.

| Component | What it helps with | Current status |
|---|---|---|
| **Core** | Run bounded jobs and recover saved progress | [Public source alpha](#try-the-source-checkout) |
| **Charles** | Investigate an unfamiliar source and suggest a job | Internal diagnostic tool |
| **Susan** | Check whether the evidence answers the original question | Internal review tool |
| **Pearson** | Preserve eligible evidence and its history | Internal store |
| **Arthur** | Run older collection instructions | Internal collector |
| **Bridge** | Preview changes and apply the exact change a person approved | Internal tool |
| **Hosea** | Coordinate human review and approval | Operating procedure |

The [roadmap](ROADMAP.md) explains which connections still need testing,
when we will review them and how your experience can guide the next choice.

## Project

Maintained by [juhyeonglee0409](https://github.com/juhyeonglee0409).
See [contributing](CONTRIBUTING.md), [private security reports](SECURITY.md),
[changes](CHANGELOG.md), the [MIT license](LICENSE) and [credits](NOTICE).
