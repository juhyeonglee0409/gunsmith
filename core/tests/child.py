"""Runs one job in its own process, so that a test can kill it or run it beside another one.

The isolated runner supplies a JSON setup. A fake clock moves only on sleep.
The optional kill field requests SIGKILL at a chosen point.
    item:N      right after the Nth item line was written
    partial:N   in the middle of the Nth item line
    children    before the children of a page reach the ledger
    settle:N    before the ledger commit of the Nth finished page; its items are already on the disk
    sent:N      right after the Nth request was answered, before anybody hears of it
"""

import json
import os
import signal
import sys
import fixture_connectors
from bench import FakeClock, default_connector
from gunsmith_core import runner
from gunsmith_core.envelope import Output, ProjectStorage, encode
from gunsmith_core.job import Grant
from gunsmith_core.policy import Tuning
from gunsmith_core.runner import run_job
from gunsmith_core.state import SharedState


def die():
    os.kill(os.getpid(), signal.SIGKILL)


def main():
    setup = json.loads(sys.argv[1])
    point, _, number = (setup.get("kill") or "").partition(":")
    number = int(number or 1)
    storage = ProjectStorage(setup["root"], state=setup["state"])
    connector = getattr(fixture_connectors, setup["connector"])() if "connector" in setup else default_connector()
    clock = FakeClock(*setup["clock"]) if "clock" in setup else None
    seen = {"item": 0, "settle": 0, "sent": 0}

    if point in {"item", "partial"}:
        real = Output.append

        def append(self, record):
            if record.get("type") == "item":
                seen["item"] += 1
                if seen["item"] == number and point == "partial":
                    os.write(self._fd, encode(record)[:40])
                    die()
            real(self, record)
            if seen["item"] == number and point == "item":
                die()
        Output.append = append
    elif point == "children":
        register = storage.ledger.register

        def stop_register(run, job, targets, parent=None):
            if parent is not None:
                die()
            return register(run, job, targets, parent)
        storage.ledger.register = stop_register
    elif point == "settle":
        settle = storage.ledger.settle

        def stop_settle(*args, **more):
            seen["settle"] += 1
            if seen["settle"] == number:
                die()
            return settle(*args, **more)
        storage.ledger.settle = stop_settle
    elif point == "sent":                               # the same place for every engine
        handle = runner.Run.handle

        def stop_handle(*args):
            seen["sent"] += 1
            if seen["sent"] == number:
                die()
            return handle(*args)
        runner.Run.handle = stop_handle

    grant = {"scope": setup["job"]["scope"]} | setup.get("grant", {})
    report = run_job(setup["job"], Grant(**grant | {"scope": tuple(grant["scope"])}), connector, storage,
                         state=SharedState(setup["state"]), tuning=Tuning(**{"delay": 0.0, "retry_waits": (0.02, 0.05)} | setup.get("tuning", {})),
                         resume=setup.get("resume"), ask=setup.get("ask", False), clock=clock)
    print(json.dumps({"run": report.run, "stop": report.stop, "outcomes": report.outcomes, "pending": report.pending,
                      "requests": report.requests, "pages": report.pages, "sites": report.sites,
                      "spent": report.spent, "slept": clock.slept if clock else None}))


main()
