"""Register scenarios and report assertion counts to the isolated runner."""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

from isolate import command

ROOT = Path(os.environ["CORE_ORIGIN"]).parent.parent

_passed = _failed = 0
_tests = []


def check(label: str, condition, seen=None) -> bool:
    global _passed, _failed
    if condition:
        _passed += 1
        print(f"  PASS {label}")
    else:
        _failed += 1
        print(f"  FAIL {label}" + (f"\n       seen: {seen!r}" if seen is not None else ""))
    return bool(condition)


def equal(label: str, seen, expected) -> bool:
    """Also prints both values, so that a report can quote them."""
    return check(f"{label}: {seen!r}" if seen == expected else f"{label}: expected {expected!r}", seen == expected, seen)


def raises(label: str, kind, call) -> bool:
    try:
        call()
    except kind:
        return check(label, True)
    except Exception as exc:                      # noqa: BLE001 - the wrong exception is the finding
        return check(label, False, exc)
    return check(label, False, "nothing raised")


def test(title: str):
    """Register a test."""
    def register(function):
        _tests.append((title, function))
        return function
    return register


def needs(package: str) -> None:
    if importlib.util.find_spec(package) is None:
        raise SystemExit(f"Missing required package: {package}")


def main() -> None:
    global _failed
    for title, function in _tests:
        print(title)
        tmp = Path(tempfile.mkdtemp(prefix="gunsmith-core-"))
        try:
            function(tmp)
        except Exception:                         # noqa: BLE001 - report it and go on with the next test
            _failed += 1
            print("  FAIL raised\n" + traceback.format_exc())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    engine = "web" if "gunsmith_core.connectors.web_scrapling" in sys.modules else "base"
    print(f"RESULT {Path(sys.argv[0]).name} {engine} {_passed} PASS / {_failed} FAIL")
    sys.exit(1 if _failed or not _passed else 0)
