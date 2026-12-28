# Gunsmith Core

A Python library and command-line demo for resumable collection jobs.
Give a job an explicit scope and request budget. Save progress locally and
check the result against the IDs you expected, even after a worker dies.

The verified alpha path is macOS on Apple silicon. Linux x86-64 and
the optional web connector are experimental. Use a local filesystem with
file locking, SQLite, process signals and a loopback interface. The base
package has no third-party runtime dependencies.

## Start with the ten-page demo

Run `python3 --version` first. Continue only with CPython 3.12, 3.13 or
3.14. If your default is older, select a supported interpreter before
creating either environment. For example, use `python3.12` in place of
`python3` in the checksum command and both `venv` commands, including
after `deactivate`. Keep `python` after activation.

Choose one input below and keep the same shell. The demo starts in a fresh
workspace so it cannot accidentally import the checkout.

**Source checkout.** From the root of this revision, select the package
directory. Installation may download build tools.

```sh
PACKAGE="$(pwd -P)/core"
```

**Local wheel.** From the directory containing the wheel, select the file
and print its SHA-256.

```sh
PACKAGE="$(pwd -P)/gunsmith_core-0.2.0a4-py3-none-any.whl"
python3 -c 'import hashlib, pathlib, sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())' "$PACKAGE"
```

Compare the result with the digest supplied separately by the maintainer
for this exact build. The checkout records it in
[verification and limits](https://github.com/juhyeonglee0409/gunsmith/blob/main/docs/verification.md#archive-digests).
Stop if the digest is unavailable or differs. A filename alone cannot identify
the build.

**With either input**, create the base environment and run the demo.

```sh
WORK="$(mktemp -d "${TMPDIR:-/tmp}/gunsmith.XXXXXXXX")"
cd -P "$WORK"
WORK="$PWD"
python3 -m venv .venv
. .venv/bin/activate
python -m pip install "$PACKAGE"
gunsmith --version
python -m gunsmith_core demo --keep "$PWD/evidence"
```

Both routes should report version `0.2.0a4` when you run `gunsmith --version`.
The demo starts a local server, stores 60 rows, then stops its worker during
the seventh request. The next worker repeats page seven. Expect **11 requests,
100 distinct IDs, no missing or duplicate rows and no pending targets**.
An operation with side effects could run twice. Use the supplied read-only data.

The default demo removes its temporary output. With `--keep`, compare the IDs
in `evidence/expected.json` with the item rows in
`evidence/project/output/catalog/` and check `evidence/arrivals.jsonl`.
Use a new absolute destination each time. Keep both stores together and keep
the output private.

## Experimental web connector

The demo allows 30 seconds to load the web connector in a fresh process.
Slow emulators with an empty Python bytecode cache can hit this limit
before the first request. Use a standard pip installation with bytecode
compilation enabled.

In the same shell, use a second environment for Scrapling. The commands
work with either input above. Installation can download dependencies.
The extra pulls in browser-related packages. The synthetic example requires
no browser download, login or external site.

```sh
deactivate
python3 -m venv "$WORK/web-env"
. "$WORK/web-env/bin/activate"
python -m pip install "${PACKAGE}[web]"
python -m gunsmith_core demo --web
```

The examples use no paid service. Paid integrations have no live validation.
The examples require a local machine, working process signals and compatible
wheels for your interpreter. Live sites, cross-version migration, multiple
hosts and exactly-once network delivery are outside this alpha's scope.

See the [repository](https://github.com/juhyeonglee0409/gunsmith) for the
[recovery guide](https://github.com/juhyeonglee0409/gunsmith/blob/main/docs/recovery.md)
and the [editable catalog](https://github.com/juhyeonglee0409/gunsmith/blob/main/docs/catalog.md).
Use [Issues](https://github.com/juhyeonglee0409/gunsmith/issues) for
sanitized examples. Follow the [security policy](https://github.com/juhyeonglee0409/gunsmith/security/policy)
for sensitive reports.

MIT © 2026 Isaac. Additional credits are in NOTICE.
