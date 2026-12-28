# Contributing to Gunsmith Core

Use [Issues](https://github.com/juhyeonglee0409/gunsmith/issues) for ordinary
questions and reproducible defects. For sensitive reports follow the
[security policy](SECURITY.md). Support is best effort.

Include the Python and package versions, operating system, expected result,
actual result and a minimal example using synthetic records. A short list
of expected IDs and the observed difference is more useful than a database
dump. Keep names, remote targets, local paths, credentials and raw logs private.

Start with the [local demo](README.md#try-the-source-checkout). Follow the
[offline suite](core/tests/README.md) to test source and installed copies
separately. Check a missing dependency and run the negative controls.
Record each untested environment. Use the [platform evidence](docs/verification.md)
to distinguish the verified Mac path from experimental Linux and web support.
The [manual workflow](.github/workflows/verify.yml) has read-only
repository access. Initial setup downloads
build tools and dependencies. Tests use temporary storage, synthetic data
and loopback servers. Keep live accounts and remote targets out of tests.

To build archives, use a clean checkout and Python 3.12 with
`build==1.5.0` and `setuptools==81.0.0` installed in a dedicated environment.
Run `python scripts/build_artifacts.py /absolute/path/to/new-directory`.
The script verifies the contents and removes local identity fields from
source archive headers. It writes files locally. Check both archive hashes
before sharing a result.
