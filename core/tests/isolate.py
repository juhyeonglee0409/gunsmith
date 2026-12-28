"""Bootstrap a test, worker, CLI or import probe under the selected interpreter."""

from contextlib import contextmanager
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import runpy
import sys
import sysconfig
import uuid

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / "src"
NAME = "gunsmith_core"


@contextmanager
def timing_lock(path):
    """Serialise competing timing trials on the same file or scenario across lanes."""
    if path is None:
        yield
        return
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def select(mode):
    if not (sys.flags.isolated and sys.dont_write_bytecode):
        raise SystemExit("Use python -I -B to isolate imports and preserve the test inputs")
    if mode == "source":
        if importlib.util.find_spec(NAME) is not None:
            raise SystemExit("Use an interpreter without an installed gunsmith_core for source checks")
        root = SRC
        sys.path.insert(0, str(root))
    elif mode == "installed":
        if sys.prefix == sys.base_prefix:
            raise SystemExit("Installed checks require a dedicated virtual environment")
        root = Path(sysconfig.get_path("purelib")).resolve()
        if not root.is_relative_to(Path(sys.prefix).resolve()) or not root.is_dir():
            raise SystemExit("Package directory is outside this environment")
        if any(Path(p).resolve() in (SRC, HERE.parent) for p in sys.path):
            raise SystemExit("Checkout on installed import path")
    else:
        raise SystemExit("Unknown import mode")
    spec = importlib.util.find_spec(NAME)
    expected = root / NAME / "__init__.py"
    if (not spec or not spec.origin or not expected.is_file() or expected.resolve() != expected
            or Path(spec.origin).resolve() != expected):
        raise SystemExit("Unexpected package origin")
    return expected


def event(**data):
    # One small append per process event, including workers killed before a normal exit.
    with open(os.environ["CORE_TRACE"], "a", encoding="utf-8") as trace:
        trace.write(json.dumps(data) + "\n")


def command(role, *args):
    ticket = uuid.uuid4().hex
    event(start=ticket, role=role)
    flags = ["-S"] if sys.flags.no_site else []
    return [sys.executable, "-I", "-B", *flags, str(Path(__file__).resolve()), role, ticket, *args]


def main():
    role, ticket, *args = sys.argv[1:]
    expected = select(os.environ["CORE_MODE"])
    if str(expected) != os.environ["CORE_ORIGIN"]:
        raise SystemExit("Child resolved a different package")
    # A fresh import is part of the probe itself. Workers may die before returning.
    if role != "probe":
        import gunsmith_core
        if Path(gunsmith_core.__file__).resolve() != expected:
            raise SystemExit("Child imported a different package")
        event(ready=ticket, role=role, origin=str(expected))
    if role in ("suite", "child"):
        # Only the fixture directory is needed after validating the package, never its parent.
        sys.path.insert(0, str(HERE))
        sys.modules["isolate"] = sys.modules[__name__]
        name = args.pop(0) if role == "suite" else "child.py"
        sys.argv = [name, *args]
        runpy.run_path(str(HERE / name), run_name="__main__")
    elif role == "cli":
        sys.argv = [NAME, *args]
        runpy.run_module(NAME, run_name="__main__", alter_sys=True)
    elif role == "probe":
        code, *args = args
        sys.argv = ["-c", *args]
        exec(code, {"__name__": "__main__"})
        if Path(sys.modules[NAME].__file__).resolve() != expected:
            raise SystemExit("Probe imported a different package")
        event(ready=ticket, role=role, origin=str(expected))
    else:
        raise SystemExit("Unknown child role")


if __name__ == "__main__":
    main()
