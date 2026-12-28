# What was verified

Start with the [ten-page catalog](../README.md#try-the-source-checkout).
It exercises the same installed package you can import from Python.

| Target | Base | Optional web |
|---|---|---|
| macOS on Apple silicon | Verified alpha path | Experimental |
| Linux x86-64 | Experimental | Experimental |

For the 0.2.0a4 archives below, local checks used CPython 3.12.10, 3.13.14 and 3.14.6 on macOS.
For each interpreter we ran the source suite, installed the wheel, and
installed a wheel rebuilt from the source distribution. Each base run
checked 1,958 assertions. Each web run checked 1,915. The tests include
synthetic fixtures. They give no assurance about any particular live site.

On 28 December 2026, [GitHub Actions](https://github.com/juhyeonglee0409/gunsmith/actions/runs/52227964745)
passed all six jobs for the [0.2.0a4 source snapshot](https://github.com/juhyeonglee0409/gunsmith/commit/1d894ff6d6b8ed02bc680161f2d7b2126a9b286f).
The matrix paired macOS 15 on Apple silicon and Ubuntu 24.04 on x86-64
with CPython 3.12, 3.13 and 3.14. The macOS 3.14 job ran on a second
attempt after the first was cancelled while waiting for a runner.

Each job tested the source, wheel and source distribution in base and web
environments. All 24 archive installations matched the input digests below
and passed the recovery demo. Linux and the web connector remain experimental.
No Windows support is claimed.

## Archive digests

When following either README with an older default interpreter, select
a supported one throughout. For example, use `python3.12 --version`,
`python3.12 -c` for the wheel checksum and `python3.12 -m venv` for
both virtual environments. Keep `python` after each activation.

These SHA-256 values identify the local 0.2.0a4 builds from the
[build instructions](../CONTRIBUTING.md). They describe these files only.
A wheel rebuilt from an sdist can have a different digest. Check the
downloaded input before installing. Keep a trusted copy of these values
separate from the files you check.

| File | SHA-256 |
|---|---|
| `gunsmith_core-0.2.0a4-py3-none-any.whl` | `4c3148edb85a6ee41f915df42c3d8268b8f8112cb27abbc5d26482472c1698b9` |
| `gunsmith_core-0.2.0a4.tar.gz` | `c0d08f3e1a8b6a1e5d49819185530a8b0d5a0567e58052222b48126c22ea281c` |

## Reading the result

The test server holds page seven while the worker stops. At that point,
six pages and 60 rows are durable. The replacement worker requests page
seven again. The server should see pages 1 through 6, page 7 twice, then
8 through 10, with at least a second between requests. The 100 expected
IDs should each appear once. The retry matters if a request has side effects.

The [independent comparison](../README.md#check-the-files-yourself) checks
IDs, request order, the interval between the two page-seven requests
and the final record. The full installation check verifies every interval.
Use the [build instructions](../CONTRIBUTING.md) to make a wheel. Set
`ROOT` to the absolute checkout path and activate a separate environment
with that wheel installed. The following command also works outside the
checkout.

```sh
python -IB "$ROOT/scripts/check_install.py"
```

Use `--web` only in an environment with the web extra installed. The test
can fail before the first request on a slow emulator. A cold web import
exceeded the 30-second probe limit during local testing. The earlier
Linux web demonstrations populated the interpreter’s bytecode cache before
starting a new process. Do not count a timed-out demo as a completed check.

## Rechecking a change

Follow the [test guide](../core/tests/README.md). Keep a record of the
exact commit, artifact digests, interpreter, architecture and failed or
skipped tests. An installation from source may resolve newer indirect
dependencies. A result only covers the files and environment actually
checked. Verify both archive formats again before distributing a change.



### Matching a report to an archive

The [manual workflow](../.github/workflows/verify.yml) runs both source
lanes, then installs each local archive in separate base and web
environments. The matrix covers CPython 3.12, 3.13 and 3.14 on macOS and
Linux. Test fixtures use loopback. Setup downloads dependencies.
Each completed archive check writes the interpreter, host architecture,
lane, filename, assertion total, `listed` status and archive SHA-256 to the
job summary. Build output can vary by interpreter. Only `listed: yes`
verifies the bytes named above. Count a `listed: no` result as a test of
that local build alone.

For a local check, use one clean virtual environment per archive and lane.
Start with `cd -P` into the working directory. Use physical paths from
`pwd -P` for the environment and archive. Avoid symlink aliases such as
`/tmp` on macOS. Install with `python -m pip install --no-cache-dir` and
the absolute local archive path. For web, append `[web]` to that path.
Set `ARCHIVE` to the file without the extra and `REPORT` to the original
JSON report from the [test guide](../core/tests/README.md). Stay in that
environment. Do not reinstall, copy or touch the report before checking.
For the web lane, replace `base` with `web`.

```sh
python -IB "$ROOT/scripts/check_release.py" base "$ARCHIVE" "$REPORT"
```

This compares the recorded pip origin and archive digest, installed modules,
test inputs and expected results. It detects changes to the recorded
inputs or substitution of a different file under the same name. The pip record’s
timestamp is checked against the estimated suite start. Fresh files,
a stable clock and a trusted local build and test process are required.
A passing check cannot establish who provided the files.
