"""Exercise rejection paths on disposable test copies with the base interpreter."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
PYTHON = [sys.executable, "-I", "-B", "-S"]
TARGET = "test_parts.py"


def trial():
    """Use the same dispatcher as the full lane, with one local input changed."""
    sys.path.insert(0, str(HERE))
    import run
    manifest = run.required()
    info = run.preflight("source", "base")
    with tempfile.TemporaryDirectory(prefix="runner-") as folder:
        result = run.execute(info, TARGET, manifest["base"][TARGET], 5, folder)
    print(result["error"] or "OK")
    return int(bool(result["error"]))


def controls():
    def require(label, args, outcome, status=1):
        proc = subprocess.run(PYTHON + args, cwd=root, capture_output=True, text=True, timeout=20)
        if proc.returncode != status or outcome not in proc.stdout + proc.stderr:
            raise SystemExit(f"{label}: expected status {status} with {outcome!r}, received {proc.returncode}")
        print(f"{label} | exit {proc.returncode} | {outcome}")

    with tempfile.TemporaryDirectory(prefix="runner-controls-") as folder:
        root = Path(folder).resolve()
        private = root / "core"
        dest = private / "tests"
        ignore = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store")
        shutil.copytree(HERE.parent / "src", private / "src", ignore=ignore)
        shutil.copytree(HERE, dest, ignore=shutil.ignore_patterns(TARGET, "__pycache__", "*.pyc"))
        full = [str(dest / "run.py"), "source", "base", "--report", str(root / "results.json")]
        require("missing file", full, f"Missing or linked required file: {TARGET}")
        check = [str(dest / "runner_checks.py"), "--trial"]
        script = dest / TARGET
        original = (HERE / TARGET).read_text()
        script.write_text(original)
        require("intact file", check, "OK", 0)
        require("missing web dependency", [full[0], "source", "web", *full[3:]], "Missing required package")
        manifest = dest / "required.json"
        data = json.loads(manifest.read_text())
        data["base"][TARGET] += 1
        manifest.write_text(json.dumps(data))
        require("wrong expected count", check, "incorrect assertion count")
        shutil.copyfile(HERE / "required.json", manifest)
        for label, source, reason in [
            ("no summary", "print('  PASS only')", "missing or ambiguous summary"),
            ("duplicate summary", "print('  PASS x'); print('RESULT test_parts.py base 1 PASS / 0 FAIL\\n' * 2)",
             "missing or ambiguous summary"),
            ("timeout", "import time; time.sleep(20)", "timeout"),
            ("skip", "print('SKIPPED: dependency absent')", "skip"),
            ("zero assertions", "print('empty\\nRESULT test_parts.py base 0 PASS / 0 FAIL')", "incorrect assertion count"),
            ("wrong engine", "print('  PASS only\\nRESULT test_parts.py web 1 PASS / 0 FAIL')", "wrong test or engine"),
            ("missing child proof", "from isolate import command; command('child')\n" + original,
             "child origin mismatch"),
        ]:
            script.write_text(source)
            require(label, check, reason)


if __name__ == "__main__":
    if sys.argv[1:] == ["--trial"]:
        raise SystemExit(trial())
    controls()
