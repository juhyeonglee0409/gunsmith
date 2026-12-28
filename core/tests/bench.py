"""Short ways to run a job in a test: isolated storage and state, short waits, a clock that can be moved."""

from __future__ import annotations

import json
import os
import pty
import signal
import subprocess
import time
from isolate import command
from pathlib import Path

from fixture_connectors import FixtureWeb
from gunsmith_core.clock import Clock
from gunsmith_core.envelope import ProjectStorage, read_records
from gunsmith_core.job import Grant
from gunsmith_core.policy import Tuning
from gunsmith_core.robots import Rules
from gunsmith_core.runner import run_job
from gunsmith_core.state import SharedState



def default_connector():
    """What a test uses that does not name a connector. The `test_scrapling_*` files set the other one."""
    if os.environ.get("GUNSMITH_TEST_ENGINE") == "scrapling":
        from fixture_scrapling import FixtureScrapling
        return FixtureScrapling()
    return FixtureWeb()


FAST = dict(delay=0.0, retry_waits=(0.02, 0.05), request_timeout=5.0)


class FakeClock(Clock):
    """Moves only when somebody sleeps or a test says so. `offset`: the monotonic clock of another process."""

    def __init__(self, at: float = 1_800_000_000.0, offset: float = 0.0):
        self.now, self.slept, self.offset = at, [], offset

    def time(self):
        return self.now

    def monotonic(self):
        return self.now + self.offset

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def web_job(seeds, scope=None, *, job="job", project="demo", revisit="once", limits=None, expected=None, **options) -> dict:
    seeds = [seeds] if isinstance(seeds, str) else list(seeds)
    return {"version": 1, "project": project, "job": job, "capability": "http_list", "seeds": seeds,
            "scope": scope or sorted({s.split("/", 3)[0] + "//" + s.split("/", 3)[2] + "/" for s in seeds}), "revisit": revisit,
            "limits": limits or {}, "expected": {"fields": ["title"], "count": None, "empty_ok": False} | (expected or {}),
            "options": {"pagination": "none"} | options}


class Bench:
    def __init__(self, tmp: Path, name: str = "p", state: str = "state", clock=None, **tuning):
        self.storage = ProjectStorage(tmp / name, state=tmp / state)
        self.state = SharedState(tmp / state)
        self.clock = clock or Clock()
        self.tuning = Tuning(**(FAST | tuning))

    def run(self, job, connector=None, grant=None, **more):
        grant = grant or Grant(tuple(job["scope"]))
        more.setdefault("tuning", self.tuning)
        report = run_job(job, grant, connector or default_connector(), self.storage, state=self.state, clock=self.clock, ask=False, **more)
        self.last = report
        return report

    def records(self, kind=None, report=None):
        path = (report or self.last).output
        return [r for r in read_records(Path(path)) if kind is None or r["type"] == kind] if path else []

    def everything(self, kind=None):
        return [r for path in self.storage.outputs() for r in read_records(path) if kind is None or r["type"] == kind]

    def titles(self):
        return sorted(r["data"]["title"] for r in self.everything("item"))

    def group(self, sites, name):
        return self.state.group("site:" + sites.url[name].split("//")[1])

    def close(self):
        self.storage.close()
        self.state.close()


def on_disk(*roots: Path) -> str:
    """Every byte that was written, as text."""
    return "\n".join(p.read_bytes().decode("latin-1") for root in roots for p in sorted(root.rglob("*")) if p.is_file())


def dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def star(text):
    """Stands in for the real parser: the `*` group only. Anything without a directive cannot be read."""
    if "GARBAGE" in text:
        raise ValueError("not a robots file")
    group, rules, times = None, [], []
    for line in text.splitlines():
        key, _, value = (x.strip() for x in line.partition(":"))
        if key.lower() == "user-agent":
            group = value
        elif group == "*" and key.lower() == "disallow" and value:
            rules.append(value)
        elif group == "*" and key.lower() == "crawl-delay":
            times.append(float(value))
        elif group == "*" and key.lower() == "request-rate":
            n, _, seconds = value.partition("/")
            times.append(float(seconds) / float(n))
    return Rules(lambda url: not any("/" + url.split("/", 3)[3].split("?")[0] == r or ("/" + url.split("/", 3)[3]).startswith(r) for r in rules), max(times, default=None))


def child(tmp: Path, job: dict, name: str = "p", state: str = "state", **more) -> subprocess.Popen:
    setup = {"root": str(tmp / name), "state": str(tmp / state), "job": job} | more
    return subprocess.Popen(command("child", json.dumps(setup)), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def finished(process: subprocess.Popen) -> dict:
    out, err = process.communicate(timeout=50)
    if process.returncode:
        raise AssertionError(f"child ended with {process.returncode}: {err[-2000:]}")
    return json.loads(out.strip().splitlines()[-1])


def killed(process: subprocess.Popen) -> bool:
    process.communicate(timeout=50)
    return process.returncode == -signal.SIGKILL


def last_run(tmp: Path, name: str = "p") -> str:
    return max((tmp / name / "output").glob("*/*.jsonl"), key=lambda p: p.stat().st_mtime).stem


def cli(tmp: Path, *args: str, typed: str | None = None, state: str = "state") -> tuple[int, str]:
    """The operator commands. `typed` goes through a pseudo-terminal; without it stdin is a pipe that says yes."""
    env = os.environ | {"GUNSMITH_PUBLIC_STATE_DIR": str(tmp / state)}
    invocation = command("cli", *args)
    if typed is None:
        done = subprocess.run(invocation, input="yes\n", capture_output=True, text=True, env=env, timeout=30)
        return done.returncode, done.stdout + done.stderr
    ours, theirs = pty.openpty()
    try:
        process = subprocess.Popen(invocation, stdin=theirs, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
        os.write(ours, typed.encode())
        out, _ = process.communicate(timeout=30)
        return process.returncode, out
    finally:
        os.close(ours)
        os.close(theirs)


def snapshot(root):
    """Compare the names and bytes of synthetic state before and after a refused open."""
    return {path.relative_to(root): path.read_bytes() if path.is_file() else None
            for path in root.rglob("*")}
