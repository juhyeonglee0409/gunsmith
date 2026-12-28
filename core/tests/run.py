"""Run one required lane against source or an installed distribution."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
sys.path.append(str(HERE))
from isolate import select, timing_lock

MANIFEST = HERE / "required.json"
WEB = ("scrapling", "curl_cffi", "protego", "anyio")
HELPERS = ("bench.py", "child.py", "fake_http2.py", "fake_sites.py", "fixture_connectors.py",
           "fixture_scrapling.py", "harness.py", "isolate.py", "run.py", "runner_checks.py")
SUMMARY = re.compile(r"^RESULT (\w+\.py) (base|web) (\d+) PASS / (\d+) FAIL$", re.M)


def required():
    data = json.loads(MANIFEST.read_text())
    if set(data) != {"base", "web"} or len(data["base"]) != 16 or len(data["web"]) != 15:
        raise SystemExit("Incomplete required-test manifest")
    names = set()
    for lane, cases in data.items():
        for name, count in cases.items():
            if (not re.fullmatch(r"test_\w+\.py", name) or type(count) is not int or count < 1
                    or name.startswith("test_scrapling") != (lane == "web")):
                raise SystemExit(f"Invalid required test: {name}")
            names.add(name)
    for name in sorted(names.union(HELPERS)):
        if not (HERE / name).is_file() or (HERE / name).is_symlink():
            raise SystemExit(f"Missing or linked required file: {name}")
    if names != {p.name for p in HERE.glob("test_*.py")}:
        raise SystemExit("Unlisted test file")
    return data


def preflight(mode, lane):
    init = select(mode)
    import gunsmith_core
    if Path(gunsmith_core.__file__).resolve() != init:
        raise SystemExit("Imported a different package")
    if mode == "installed":
        dist = importlib.metadata.distribution("gunsmith-core")
        direct = json.loads(dist.read_text("direct_url.json") or "{}")
        if (dist.version != gunsmith_core.__version__ or Path(dist.locate_file("")).resolve() != init.parent.parent
                or direct.get("dir_info", {}).get("editable") or not dist.files
                or "gunsmith_core/__init__.py" not in {str(p) for p in dist.files}):
            raise SystemExit("Installed package and metadata disagree or editable install detected")
    deps = {}
    if lane == "web":
        for package in WEB:
            if importlib.util.find_spec(package) is None:
                raise SystemExit(f"Missing required package: {package}")
            deps[package] = importlib.metadata.version(package)
        if not shutil.which("openssl"):
            raise SystemExit("Web protocol tests require openssl")
    elif importlib.util.find_spec("scrapling") is not None:
        raise SystemExit("Use a base-only interpreter or python -I -B -S for source base")
    files = sorted(init.parent.rglob("*.py"))
    if any(p.is_symlink() or not p.resolve().is_relative_to(init.parent) for p in files):
        raise SystemExit("Linked package file")
    return {"mode": mode, "lane": lane, "origin": str(init), "version": gunsmith_core.__version__,
            "interpreter": sys.executable, "python": platform.python_version(), "platform": platform.platform(),
            "dependencies": deps, "runtime": {str(p.relative_to(init.parent)): digest(p) for p in files},
            "tests": {p.name: digest(p) for p in [MANIFEST, *sorted(HERE.glob("*.py"))]}}


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def group(name):
    return name.replace("test_scrapling_", "test_")


def assess(name, lane, expected, output, status):
    text = output.decode("utf-8", "replace")
    matches = SUMMARY.findall(text)
    result = dict(name=name, expected=expected, returncode=status, passed=0, failed=0,
                  stdout_sha256=sha256(output).hexdigest())
    if len(matches) == 1:
        target, engine, passed, failed = matches[0]
        result.update(engine=engine, passed=int(passed), failed=int(failed))
    expected_target = name if name in {"test_scrapling_phase.py", "test_scrapling_http2.py"} else group(name)
    if status is None:
        error = "timeout"
    elif re.search(r"^\s*SKIP(?:PED)?\b", text, re.M | re.I):
        error = "skip"
    elif (len(matches) != 1 or text.count("\nRESULT ") != 1
          or not SUMMARY.fullmatch(text.rstrip().splitlines()[-1])):
        error = "missing or ambiguous summary"
    elif target != expected_target or engine != lane:
        error = "wrong test or engine"
    elif status or int(failed) or "  FAIL " in text:
        error = "failed assertions or nonzero exit"
    elif int(passed) != expected or len(re.findall(r"^  PASS ", text, re.M)) != expected:
        error = "incorrect assertion count"
    else:
        error = None
    result["error"] = error
    result["timing"] = [json.loads(line[7:]) for line in text.splitlines() if line.startswith("TIMING ")]
    result["counts"] = [json.loads(line[7:]) for line in text.splitlines() if line.startswith("COUNTS ")]
    if error:
        for line in text.splitlines():
            if line.startswith(("  FAIL ", "RESULT ", "SKIP", "Traceback", "  File ", "ModuleNotFound",
                                "ImportError", "RuntimeError", "TypeError", "ValueError", "AssertionError",
                                "NameError", "AttributeError", "KeyError", "OSError", "PermissionError")):
                print(line[:400], file=sys.stderr)
    return result


def execute(info, name, expected, timeout, folder, *, charset_lock=None):
    root = Path(folder).resolve()
    for sub in ("home", "work", "temp"):
        (root / sub).mkdir()
    trace = root / "events"
    env = {"HOME": str(root / "home"), "PATH": os.environ["PATH"], "TMPDIR": str(root / "temp"),
           "GUNSMITH_STATE_DIR": str(root / "old"), "GUNSMITH_PUBLIC_STATE_DIR": str(root / "state"),
           "CORE_TRACE": str(trace), "CORE_MODE": info["mode"], "CORE_ORIGIN": info["origin"],
           "CORE_LANE": info["lane"], "LC_ALL": "C", "NO_PROXY": "*"}
    if charset_lock is not None:
        env["CORE_CHARSET_LOCK"] = str(charset_lock.resolve())
    flags = ["-S"] if sys.flags.no_site else []
    command = [sys.executable, "-I", "-B", *flags, str(HERE / "isolate.py"), "suite", "suite", name]
    start = time.monotonic()
    with subprocess.Popen(command, cwd=root / "work", env=env, start_new_session=True,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as child:
        try:
            data, _ = child.communicate(timeout=timeout)
            status = child.returncode
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            data, _ = child.communicate()
            status = None
    result = assess(name, info["lane"], expected, data, status)
    result["elapsed_s"] = round(time.monotonic() - start, 3)
    events = [json.loads(line) for line in trace.read_text().splitlines()] if trace.exists() else []
    starts = Counter([("suite", "suite")] + [(e["role"], e["start"]) for e in events if "start" in e])
    origins = Counter((e["role"], e["ready"]) for e in events if e.get("origin") == info["origin"])
    result["origins"] = dict(Counter(role for role, _ in origins.elements()))
    result["web_drivers"] = sum(e.get("driver") == "scrapling" for e in events)
    if (info["lane"] == "web") != bool(result["web_drivers"]):
        result["error"] = result["error"] or "missing or unexpected web execution"
    if starts != origins:
        result["error"] = result["error"] or "child origin mismatch"
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("source", "installed"))
    parser.add_argument("lane", choices=("base", "web"))
    parser.add_argument("--report", required=True, type=Path, help="new JSON file outside the checkout")
    parser.add_argument("--locks", type=Path, help="shared lock directory when running several lanes")
    parser.add_argument("--rotate", type=int, default=0, help="rotate file order without dropping any tests")
    parser.add_argument("--jobs", choices=(1, 2, 3), default=1, type=int,
                        help="parallel files with separate temporary roots (default 1)")
    parser.add_argument("--timeout", type=int, default=300, help="per-file timeout in seconds")
    args = parser.parse_args()
    tests = required()[args.lane]
    info = preflight(args.mode, args.lane)
    if args.report.exists() or args.report.resolve().is_relative_to(HERE.parent):
        parser.error("choose a new report destination outside the build root")
    order = list(tests)
    offset = args.rotate % len(order)
    info.update(timeout_s=args.timeout, rotate=offset, jobs=args.jobs)
    start = time.monotonic()

    def run_one(name):
        path = args.locks / (group(name) + ".lock") if args.locks else None
        # Only the list-scaling scenario measures time in the charset suite.
        charset = group(name) == "test_charsets.py"
        with timing_lock(None if charset else path), tempfile.TemporaryDirectory(prefix="core-suite-") as directory:
            result = execute(info, name, tests[name], args.timeout, directory, charset_lock=path if charset else None)
        print(name, result["passed"], "passed,", result["failed"], "failed,",
              result["elapsed_s"], "s,", result["error"] or "OK", flush=True)
        return result

    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        info["results"] = list(pool.map(run_one, order[offset:] + order[:offset]))
    info["elapsed_s"] = round(time.monotonic() - start, 3)
    info["ok"] = all(not r["error"] for r in info["results"])
    with args.report.open("x", encoding="utf-8") as dest:
        json.dump(info, dest, indent=2)
        dest.write("\n")
    return 0 if info["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
