"""Match an installed regression report to this checkout and the pip input archive."""

import argparse
from hashlib import sha256
from importlib import metadata, util
import json
from pathlib import Path
import platform
import re
import sys
import sysconfig
import tomllib

CORE = Path(__file__).resolve().parents[1] / "core"
TESTS = CORE / "tests"
SOURCE = CORE / "src/gunsmith_core"


def require(test, message):
    if not test:
        raise SystemExit(message)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def modules(root):
    paths = sorted(root.rglob("*.py"))
    require(root.resolve() == root and all(p.resolve() == p for p in paths), "linked module")
    return {str(p.relative_to(root)): digest(p) for p in paths}


def check_suite(report, mode, lane):
    """Check inventory and results. run.py checks the full subprocess traces."""
    manifest = json.loads((TESTS / "required.json").read_text())
    expected = manifest[lane]
    require(report["ok"] is True and (report["mode"], report["lane"]) == (mode, lane),
            "wrong target or unsuccessful suite")
    inputs = {p.name: digest(p) for p in [TESTS / "required.json", *TESTS.glob("*.py")]}
    require(report["tests"] == inputs, "test inputs changed")
    runtime = modules(SOURCE)
    require(runtime and report["runtime"] == runtime, "different runtime")
    rows = report["results"]
    require(len(rows) == len(expected) and {r["name"] for r in rows} == set(expected),
            "duplicate or missing test")
    for row in rows:
        count = expected[row["name"]]
        require(row["error"] is None and row["returncode"] == row["failed"] == 0
                and row["expected"] == row["passed"] == count > 0
                and row["engine"] == lane and row["origins"].get("suite") == 1
                and (row["web_drivers"] > 0 if lane == "web" else row["web_drivers"] == 0),
                "failed or inconsistent test result")
    return sum(expected.values())


def check_install(report, lane, archive):
    require(sys.flags.isolated and sys.prefix != sys.base_prefix, "use -I in the installed venv")
    require((report["interpreter"], report["python"], report["platform"]) ==
            (sys.executable, platform.python_version(), platform.platform()), "environment mismatch")
    dist = metadata.distribution("gunsmith-core")
    root = Path(sysconfig.get_path("purelib"))
    package = root / "gunsmith_core"
    require(root.is_relative_to(Path(sys.prefix)) and Path(dist.locate_file("")).resolve() == root,
            "wrong distribution root")
    init = package / "__init__.py"
    spec = util.find_spec("gunsmith_core")
    require(spec and spec.origin == report["origin"] == str(init)
            and modules(package) == report["runtime"], "installed modules differ")
    version, = re.findall(r'^__version__ = "([^"]+)"$', (SOURCE / "__init__.py").read_text(), re.M)
    require(dist.version == version == report["version"], "version mismatch")
    pins = tomllib.loads((CORE / "pyproject.toml").read_text())["project"]["optional-dependencies"]
    web = {}
    for pin in pins["web"]:
        name, value = pin.split("==")
        web[name.partition("[")[0].lower()] = value
    require((util.find_spec("scrapling") is not None) == (lane == "web"), "wrong environment")
    require(report["dependencies"] == (web if lane == "web" else {}), "wrong dependency report")
    for key, value in report["dependencies"].items():
        require(metadata.version(key) == value, "dependency changed")
    require(archive.is_file() and not archive.is_symlink(), "missing or linked archive")
    archive = archive.resolve()
    prefix = f"gunsmith_core-{version}"
    require(archive.name in (prefix + "-py3-none-any.whl", prefix + ".tar.gz"), "wrong filename")
    source = json.loads(dist.read_text("direct_url.json") or "{}")
    require(source.get("url") == archive.as_uri(), "wrong archive path")
    checksum = digest(archive)
    require(source.get("archive_info", {}).get("hashes", {}).get("sha256") == checksum,
            "archive digest mismatch")
    return checksum


def check_install_time(report_path, elapsed):
    # A report from a previous install can have identical Python modules.
    dist = metadata.distribution("gunsmith-core")
    origins = [p for p in dist.files or () if str(p).endswith(".dist-info/direct_url.json")]
    require(len(origins) == 1, "missing installation record")
    record = Path(dist.locate_file(origins[0]))
    require(not record.is_symlink() and record.is_file(), "missing installation record")
    require(type(elapsed) in (float, int) and elapsed > 0, "invalid suite time")
    # run.py writes the report after the suite, rounding elapsed seconds to 1 ms.
    start = report_path.stat().st_mtime_ns - int(elapsed * 1_000_000_000)
    require(record.stat().st_mtime_ns <= start + 1_000_000, "installation changed after suite start")


def listed(filename, checksum):
    guide = (CORE.parent / "docs/verification.md").read_text()
    prefix = f"| `{filename}` | "
    matches = [line for line in guide.splitlines() if line.startswith(prefix)]
    return "yes" if matches == [f"{prefix}`{checksum}` |"] else "no"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lane", choices=("base", "web"))
    parser.add_argument("archive", type=Path)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    report = json.loads(args.report.read_bytes())
    assertions = check_suite(report, "installed", args.lane)
    checksum = check_install(report, args.lane, args.archive)
    check_install_time(args.report, report["elapsed_s"])
    status = listed(args.archive.name, checksum)
    print(f"- {platform.system()} {platform.machine()} / CPython {platform.python_version()} / "
          f"{args.lane} / {args.archive.name} / {assertions} assertions / listed: {status} / SHA-256 `{checksum}`")


if __name__ == "__main__":
    main()
