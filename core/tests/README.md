# Offline Core tests

Run these tests from a clean directory outside the source and build trees. Use POSIX Python 3.12 or later with SQLite, PTYs, local sockets, file locks and process signals. Platform support requires separate evidence. The web lane uses the HTTP connector and needs its optional Python dependencies, plus an openssl executable for disposable local TLS fixtures. No browser process, account or external site is needed. The HTTP servers bind only to loopback.

Set TESTS to the absolute path of this directory and OUT to a fresh private directory. Use interpreters with a clean HOME and TMPDIR. Set SOURCE_WEB to a Python with the web dependencies and no installed Core. Set INSTALLED_BASE and INSTALLED_WEB to Python executables in separate non-editable environments containing the artifact under test. Keep these paths outside the checkout.

```sh
python3 -I -B -S "$TESTS/run.py" source base --report "$OUT/source-base.json"
"$SOURCE_WEB" -I -B "$TESTS/run.py" source web --report "$OUT/source-web.json"
"$INSTALLED_BASE" -I -B "$TESTS/run.py" installed base --report "$OUT/installed-base.json"
"$INSTALLED_WEB" -I -B "$TESTS/run.py" installed web --report "$OUT/installed-web.json"
python3 -I -B -S "$TESTS/runner_checks.py"
```

Repeat the two installed lanes for each artifact and record its hash. A base result covers synthetic standard-library connectors. A web result separately requires actual Scrapling driver execution in every file. Some cases intentionally switch to a second fixture or simulate accounting without sending a request. The tests include no paid connector.

## Execution and evidence

- `required.json` lists all mandatory entry points and expected assertion counts. A wrapper reruns its target with a different default engine. The two lanes have separate evidence and neither substitutes for the other.
- Each entry point runs in a fresh process group, with its own working directory, HOME, temporary directory and storage. Each job creates synthetic data. Intentional termination uses only test-owned worker processes. The default timeout is 300 seconds per file. A timeout terminates the test process group.
- Source mode selects only the sibling source tree. Installed mode requires the environment's distribution metadata and package origin to agree. Probes, worker processes and CLI checks must verify the same origin. Never set PYTHONPATH to choose an installation.
- The default is sequential. For concurrent invocations, pass the same `--locks "$OUT/locks"` to each one to serialize matching groups. For charset coverage the lock only surrounds the timed 1,000-link and 4,000-link pair. The optional `--jobs 2` or `--jobs 3` runs independent files concurrently, and `--rotate N` changes the starting index. Use sequential runs to investigate load effects and preserve all first observations.
- Inspect exit status and the JSON report. Missing inputs or prerequisites can abort before report creation. Each finished report includes script counts, entry-point timings, package and input hashes, origin matches, web driver calls and production-delay samples for resume. A skip, wrong engine, missing summary, mismatched assertion count, worker without origin evidence, timeout or failed assertion fails the lane.
- `runner_checks.py` uses temporary source copies. It checks rejection of missing files and dependencies, altered counts, absent or repeated summaries, hangs, skipped and empty runs, engine mismatch and missing child proof. It also checks that a real intact file succeeds.
- Run `python -IB scripts/check_install.py` in an installed base environment or add `--web` for the optional environment. Run it from the repository root. It uses a fresh output directory, verifies installed origins, checks every ID and arrival and reopens both SQLite stores. A local catalog does not establish live-site compatibility.
