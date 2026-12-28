"""Transport completion and a usable document are separate events."""

import sqlite3
from unittest.mock import patch
from contextlib import contextmanager
from types import SimpleNamespace
from dataclasses import replace

from harness import check, equal, main, raises, test
from bench import Bench, FakeClock
from gunsmith_core.keys import Scope, site_group
from gunsmith_core.outcomes import Signal
from gunsmith_core.policy import Funds, Policy, Permit, Refused, Wait
from gunsmith_core.state import Authority


URL = "http://127.0.0.1:31552/list"
GROUP = site_group(URL)


@contextmanager
def observation(tmp, scope, *, slots, clock, delay=0):
    """Exercise the real policy and ledger with one synthetic target, no transport driver."""
    b = Bench(tmp, clock=clock, delay=delay, per_group=slots)
    ledger = b.storage.ledger
    limits = dict(requests=10, pages=1, seconds=20, spend=0)
    ledger.open_run("visit", "fixture", clock.time(), limits, {})
    ledger.register("visit", "fixture", [("target", "every_run")])
    policy = Policy(state=b.state, ledger=ledger, run="visit", job="fixture", limits=limits,
                    scope=Scope(scope), tuning=b.tuning, clock=clock, across_runs=True)
    try:
        yield SimpleNamespace(policy=policy, target="target")
    finally:
        policy.close()
        b.close()


def totals(gate):
    ledger, run = gate.policy.ledger, gate.policy.run
    row = ledger.run(run)
    return row["requests"], row["pages"], ledger.visit(run, gate.target)["sends"]


def ask(gate):
    return gate.policy.check(GROUP, URL, target=gate.target)


@test("One slot can serve a resource after the document has arrived, with the original pacing")
def _(tmp):
    clock = FakeClock()
    with observation(tmp, [URL], slots=1, clock=clock, delay=1) as gate:
        policy = gate.policy
        doc = ask(gate)
        policy.received(doc)
        equal("reservation still occupies its slot", ask(gate), Wait("slot"))
        policy.leaving(doc, True)
        policy.received(replace(doc))
        equal("a foreign callback cannot free the slot", ask(gate), Wait("slot"))
        policy.received(doc)
        policy.received(doc)
        equal("a completed transport still sets the interval", ask(gate), Wait("pace", 1.0))
        clock.sleep(1)
        child = ask(gate)
        check("one child allowed", isinstance(child, Permit))
        policy.leaving(child, True)
        clock.sleep(1)
        policy.observe(doc, Signal.UNCLEAR)
        policy.received(doc)
        policy.observe(doc, Signal.RATE_LIMITED)
        equal("late answers and releases leave the child occupying the slot", ask(gate), Wait("slot"))
        policy.observe(child, Signal.UNCLEAR)
        equal("both sends count towards exactly one page", totals(gate), (2, 1, 2))
        equal("no rest from a duplicate answer", policy.state.group(GROUP.id).strikes, 0)


@test("Releasing a probe transport slot does not close the hold or permit its own resources")
def _(tmp):
    clock = FakeClock()
    with observation(tmp, [URL], slots=1, clock=clock) as gate:
        policy = gate.policy
        limited = ask(gate)
        policy.leaving(limited, True)
        policy.observe(limited, Signal.RATE_LIMITED, resume_at=clock.time() + 4)
        clock.sleep(4)
        probe = ask(gate)
        check("a single probe", isinstance(probe, Permit) and probe.probe)
        policy.leaving(probe, True)
        policy.received(probe)
        equal("body available, verdict pending", ask(gate), Wait("probe"))
        equal("strike still visible", policy.state.group(GROUP.id).strikes, 1)
        policy.observe(probe, Signal.OK)
        equal("content verified", policy.state.group(GROUP.id).strikes, 0)
        following = ask(gate)
        check("back to ordinary admission", isinstance(following, Permit) and not following.probe)
        policy.leaving(following, True)
        policy.observe(following, Signal.UNCLEAR)
        equal("no charge for the withheld resource", totals(gate), (3, 1, 3))


@test("A failed pre-send marker cannot debit the synthetic grant")
def _(tmp):
    from gunsmith_core import site_waits
    with observation(tmp, [URL], slots=1, clock=FakeClock(), delay=1) as gate:
        gate.policy.limits["spend"] = 1
        failure = sqlite3.OperationalError("marker failure")
        rejected = False
        with patch.object(site_waits, "mark_unfinished", side_effect=failure) as mark:
            try:
                gate.policy.check(GROUP, URL, target=gate.target, cost=1)
            except sqlite3.OperationalError as exc:
                rejected = exc is failure
        equal("refusal reaches caller before a send", (rejected, mark.call_count, totals(gate)),
              (True, 1, (0, 0, 0)))
        equal("no shared reservation survives",
              gate.policy.state._db.execute("SELECT count(*) FROM charges").fetchone()[0], 0)


def paid_attempt(gate, amount=1):
    cap = Authority(29, 3, 0, 10**12, GROUP.id)
    gate.policy.allowance = lambda group, now: Funds(cap.ceiling, cap)
    return gate.policy.check(GROUP, URL, target=gate.target, cost=amount)


def holds(gate):
    return [tuple(r) for r in gate.policy.state._db.execute(
        "SELECT run, amount, state FROM charges ORDER BY id")]


@test("A rejected reservation restores exactly this attempt's allowance")
def _(tmp):
    with observation(tmp, [URL], slots=1, clock=FakeClock(), delay=1) as gate:
        p = gate.policy
        db = p.ledger._db
        prior = p.state.charge(p.job, GROUP.id, "previous", 1, p.clock.time(),
                               Authority(29, 3, 0, 10**12, GROUP.id))
        p.state.bill(prior, False, p.clock.time())
        p.clock.sleep(5)
        db.execute("CREATE TEMP TRIGGER reject_debit BEFORE INSERT ON reservations "
                   "BEGIN SELECT RAISE(ABORT,'reject reservation'); END")
        raises("local storage rejection reaches caller", sqlite3.IntegrityError,
               lambda: paid_attempt(gate, 2))
        equal("all local counters rolled back", (totals(gate), p.ledger.run(p.run)["spent"]),
              ((0, 0, 0), 0))
        equal("no local debit", db.execute("SELECT count(*) FROM reservations").fetchone()[0], 0)
        equal("retain only the unrelated uncertainty", holds(gate), [("previous", 1, "uncertain")])
        db.execute("DROP TRIGGER reject_debit")
        equal("uncertain unit cannot fund a retry", paid_attempt(gate, 3), Refused("run", "spend_limit"))
        permitted = paid_attempt(gate, 2)
        check("retry uses only the released amount", isinstance(permitted, Permit))
        if isinstance(permitted, Permit):
            p.cancel_unsent(permitted)
        equal("cancellation leaves prior funds untouched", holds(gate), [("previous", 1, "uncertain")])


@test("An exception after a committed reservation preserves both sides")
def _(tmp):
    with observation(tmp, [URL], slots=1, clock=FakeClock()) as gate:
        ledger = gate.policy.ledger
        reserve = ledger.reserve

        def interrupted(*args, **kwargs):
            reserve(*args, **kwargs)
            raise InterruptedError("after commit")

        with patch.object(ledger, "reserve", side_effect=interrupted):
            raises("post-commit failure propagates", InterruptedError, lambda: paid_attempt(gate))
        equal("committed counters survive", totals(gate), (1, 1, 1))
        equal("reservation stays linked", ledger._db.execute(
            "SELECT charge FROM reservations").fetchone()[0],
            gate.policy.state._db.execute("SELECT id FROM charges").fetchone()[0])
        equal("retain the pending hold", holds(gate), [("visit", 1, "reserved")])


@test("An open transaction, unreadable evidence or a failed withdrawal cannot create credit")
def _(tmp):
    for case in ("open", "unreadable", "withdrawal"):
        folder = tmp / case
        folder.mkdir()
        with observation(folder, [URL], slots=1, clock=FakeClock()) as gate:
            p = gate.policy
            db = p.ledger._db
            if case == "open":
                db.execute("BEGIN")
            elif case == "unreadable":
                db.set_authorizer(lambda op, name, *a: sqlite3.SQLITE_DENY
                                  if op == sqlite3.SQLITE_READ and name == "reservations"
                                  else sqlite3.SQLITE_OK)
            else:
                p.state._db.execute("CREATE TEMP TRIGGER reject_release BEFORE DELETE ON charges "
                                    "BEGIN SELECT RAISE(ABORT,'reject release'); END")
            try:
                with patch.object(p.ledger, "reserve", side_effect=sqlite3.OperationalError("stop")):
                    raises(case + " propagates a storage error", sqlite3.Error, lambda: paid_attempt(gate))
                equal(case + " keeps the hold", holds(gate), [("visit", 1, "reserved")])
            finally:
                db.set_authorizer(None)
                if db.in_transaction:
                    db.rollback()



@test("A lost correction cannot leave a reservation attached to a reused charge number")
def _(tmp):
    second = "http://127.0.0.1:31553/list"
    for across in (False, True):
        folder = tmp / str(across)
        folder.mkdir()
        with observation(folder, [URL, second], slots=1, clock=FakeClock()) as gate:
            p = gate.policy
            p.across_runs = across
            p.limits["spend"] = 3
            db = p.ledger._db
            challenged = SimpleNamespace(kind="interactive")
            claim = SimpleNamespace(about="target", target=gate.target)
            with (patch.object(p.state, "check_for", return_value=challenged),
                  patch.object(p, "corrected", return_value=claim),
                  patch.object(p.state, "claim_correction", return_value=False)):
                refusal = p.check(GROUP, URL, target=gate.target, cost=1)
            equal("the failed claim stops this group", refusal, Refused("group", "bot_check_interactive"))
            equal("no local attempt survives", (totals(gate), p.ledger.run(p.run)["spent"]),
                  ((0, 0, 0), 0))
            equal("no stale reservation or shared hold",
                  (db.execute("SELECT count(*) FROM reservations").fetchone()[0], holds(gate)), (0, []))
            db.execute("CREATE TEMP TRIGGER stop_write BEFORE INSERT ON reservations "
                       "BEGIN SELECT RAISE(ABORT,'local write'); END")
            raises("second group reaches the ledger", sqlite3.IntegrityError,
                   lambda: p.check(site_group(second), second, target=gate.target, cost=1))
            equal("the second hold was released", holds(gate), [])


@test("A second failure cannot hide an interruption during reservation")
def _(tmp):
    with observation(tmp, [URL], slots=1, clock=FakeClock()) as gate:
        p = gate.policy
        interruption = KeyboardInterrupt("cancel")
        error = sqlite3.DatabaseError("unavailable")
        with (patch.object(p.ledger, "reserve", side_effect=interruption),
              patch.object(p.ledger, "reservation_absent", side_effect=error)):
            try:
                paid_attempt(gate)
            except BaseException as raised:
                check("original interruption remains primary", raised is interruption)
                check("cleanup error remains available", raised.__cause__ is error)
            else:
                check("interruption propagated", False)
        equal("no credit created", holds(gate), [("visit", 1, "reserved")])



if __name__ == "__main__":
    main()
