"""C1: may this request go out now, and what does its answer mean for the next one.

`check` belongs at the last point before the send. A check that sits in front of a tool's own queue
lets queued requests out after a block. A Permit is a send: whoever gets one sends exactly one
request and then calls `observe`.
"""

from __future__ import annotations

from functools import partial
import itertools
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from . import __version__
from .clock import Clock
from .keys import LimitGroup, Scope
from .ledger import Ledger
from .outcomes import Signal
from .state import Authority, Correction, SharedState


LOOKED = "bot_check_passive"        # why a group is left after a look that did not show the content


@dataclass(frozen=True)
class Tuning:
    """Defaults of the brief, section 2.4. The caller may set others; a job may not."""
    delay: float = 1.0
    per_group: int = 2
    overall: int = 4
    default_rest: float = 7200.0
    drop_rest: float = 7200.0
    strikes: int = 3
    block_streak: int = 5
    retries: int = 2
    retry_waits: tuple[float, ...] = (2.0, 5.0)     # not in the brief, which asks for growing waits
    max_wait: float = 1800.0
    max_redirects: int = 5
    request_timeout: float = 30.0                   # not in the brief


@dataclass(frozen=True)
class PendingSend:
    """State to restore only if the connection opens but the request is refused before sending."""
    authority: Authority | None
    shared_pace: tuple[float, float] | None
    run_pace: tuple | None
    page_added: bool
    sequence: str | None


@dataclass(frozen=True)
class Permit:
    group: LimitGroup
    batch: int
    probe: bool
    policy: bool                    # a robots lookup, not content
    reservation: int | None = None
    target: str | None = None
    correction: int | None = None   # the one request that an operator's correction allows
    charge: int | None = None       # the same money as `reservation`, where every storage folder can see it
    number: int = 0                 # tells the sends of one run apart
    pending: PendingSend | None = None


@dataclass
class _Dispatch:
    """Transient state while one reservation awaits a verdict."""
    permit: Permit
    received: bool = False


@dataclass(frozen=True)
class Wait:
    """Not now. `seconds` is None when only an answer that is still out can change it."""
    why: str                        # pace | slot | probe | rest
    seconds: float | None = None


@dataclass(frozen=True)
class Refused:
    """Not in this run. `level` says what is refused: the run, the page, the group or this URL."""
    level: str
    reason: str
    until: float | None = None


@dataclass(frozen=True)
class Funds:
    """What a paid send may draw on: what the run may spend in all, and the confirmation that pays, if one does."""
    limit: float
    authority: Authority | None = None


@dataclass
class Verdict:
    events: list[dict] = field(default_factory=list)


class Policy:
    def __init__(self, *, state: SharedState, ledger: Ledger, run: str, job: str, limits: dict, scope: Scope,
                 tuning: Tuning, clock: Clock, allowance: Callable[[LimitGroup, float], Funds | str] | None = None,
                 across_runs: bool = False):
        """`allowance` says how much this run may spend on a group at this moment, or why nothing.
        `across_runs`: the distance between two sends holds between runs too, and counts from when one left."""
        self.state, self.ledger, self.run, self.job = state, ledger, run, job
        self.limits, self.scope, self.tuning, self.clock = limits, scope, tuning, clock
        self.allowance, self.across_runs = allowance, across_runs
        self._guard = threading.RLock()
        self._locks: dict[str, object] = {}
        self._site_answers: dict[str, float] = {}  # wall time of last settled request for a site handoff
        self._site_delays: dict[str, float] = {}   # interval already committed under this ownership
        self._flying: dict[str, int] = {}
        self._numbers = itertools.count(1)
        self._out: dict[int, _Dispatch] = {}        # awaiting a verdict, including responses still rendering
        self._probing: set[str] = set()
        self._last: dict[str, float] = {}           # group -> monotonic time of the latest send
        self._unsent: dict[str, int] = {}           # group -> its send that has not left yet, with `across_runs`
        self._delay: dict[str, float] = {}          # group -> longer interval asked for by robots.txt
        self._until: dict[str, float] = {}          # group -> monotonic time until which a send before this run, or in an earlier part of it, holds it back
        self._gone: dict[str, str] = {}             # group -> why it is out for the rest of this run

    # ------------------------------------------------------------ before the send

    def corrected(self, group: LimitGroup) -> Correction | None:
        """The unused correction of this group's open question. It allows one request, for its own target."""
        held = self.state.check_for(group.id)
        if held is None or held.kind != "interactive":
            return None
        correction = self.state.correction_for(held.id)
        usable = (correction and correction.version == __version__
                  and correction.state == "recorded" and correction.job == self.job)
        return correction if usable else None

    def check(self, group: LimitGroup, url: str, *, target: str | None, policy: bool = False, cost: int = 0,
              in_scope: bool | None = None, sequence: str | None = None) -> Permit | Wait | Refused:
        """`in_scope` is only for the robots.txt of an allowed origin, which the paths may not cover.
        `sequence` names the row that counts the tries of this request over restarts, and a robots lookup."""
        with self._guard:
            gid = group.id
            if not (self.scope.allows(url) if in_scope is None else in_scope):
                return Refused("url", "out_of_scope")
            if gid in self._gone:
                return Refused("group", self._gone[gid])
            if not self._own(group):
                return self._leave(gid, "group_in_use")
            if gid in self._gone:                   # an earlier part of this run had its look
                return Refused("group", self._gone[gid])
            held, correction, uses = self.state.check_for(gid), None, False
            if held is not None and held.kind == "interactive":
                correction = self.corrected(group)
                # A page may need its robots lookup first, which does not use its correction up. A corrected
                # lookup says nothing about pages.
                uses = correction is not None and (correction.about == "lookup") == policy
                if correction is None or (uses and correction.target != (sequence if policy else target)) or (correction.about == "lookup" and not policy):
                    return self._leave(gid, "bot_check_interactive")
            now, state = self.clock.time(), self.state.group(gid)
            # A correction puts aside the rest that this check caused, and no other one.
            until = state.rate_until if correction else state.until
            if until > now:
                return Wait("rest", until - now)
            flying = self._flying.get(gid, 0)
            if gid in self._probing or (state.needs_probe and flying):
                return Wait("probe")
            if flying >= self.tuning.per_group or sum(self._flying.values()) >= self.tuning.overall:
                return Wait("slot")
            tick = self.clock.monotonic()
            asked = self._delay.get(gid, 0.0)
            delay = max(self.tuning.delay, asked)
            # For an ordinary site there is no reliable write notification. With
            # positive pacing, hold this group until we have an upper bound on
            # the previous send. Other groups and zero-delay slots stay independent.
            if flying and delay > 0 and gid.startswith("site:") and not self.across_runs:
                return Wait("slot")
            if gid in self._unsent:
                return Wait("pace", delay)          # which begins when that one leaves
            due = max(self._last.get(gid, float("-inf")) + delay, self._until.get(gid, float("-inf")))
            if due > tick:
                return Wait("pace", due - tick)
            limits, charge, pending = self.limits, None, None
            if cost:
                funds = self.allowance(group, now) if self.allowance else Funds(limits["spend"] or 0)
                if isinstance(funds, str):              # a confirmation can end while the run goes on
                    return Refused("run", funds)
                limits = limits | {"spend": funds.limit}
                if self.across_runs or uses:
                    prior = self.ledger.pace(self.run, gid)
                    visit = self.ledger.visit(self.run, target) if target is not None else None
                    pending = PendingSend(funds.authority, self.state.pace(gid), tuple(prior) if prior else None,
                                          not policy and not (visit and visit["paged"]), sequence)
                charge = self.state.charge(self.job, gid, self.run, cost, now, funds.authority)
                if charge is None:
                    return Refused("run", "spend_limit")
            look = held is not None and held.kind == "passive" and not policy       # on the disk before the send, so that a crash uses it up
            mark = None
            if gid.startswith("site:") and delay > self._site_delays.get(gid, -1.0):
                mark = partial(self.state.mark_site_send, gid[5:], now, delay)
            try:
                taken = self.ledger.reserve(self.run, self.job, target, gid, page=not policy, cost=cost,
                                            limits=limits, now=now, sequence=sequence, charge=charge,
                                            delay=delay, asked=asked, looked=look, before_reserve=mark)
            except BaseException as failure:
                # A failed call can still have committed. Retain ambiguous holds.
                try:
                    if charge is not None and self.ledger.reservation_absent(self.run, charge, gid):
                        self.state.withdraw(charge)
                except Exception as cleanup:
                    raise failure from cleanup
                raise
            if isinstance(taken, str):
                if charge is not None:
                    self.state.withdraw(charge)
                return Refused("page" if taken == "page_limit" else "run", taken)
            if uses and not self.state.claim_correction(correction, now):
                if charge is not None:
                    # No permit will be issued. Undo the local entry before freeing
                    # its shared charge id, which SQLite may reuse on the next insert.
                    self.ledger.cancel_unsent(self.run, taken[0], charge, page_added=pending.page_added,
                                              sequence=pending.sequence, previous_pace=pending.run_pace)
                    self.state.withdraw(charge)
                return self._leave(gid, "bot_check_interactive")
            if mark is not None:
                self._site_delays[gid] = delay
            self._flying[gid] = flying + 1
            self._last[gid] = tick
            if state.needs_probe:
                self._probing.add(gid)
            number = next(self._numbers)
            if self.across_runs:
                self._unsent[gid] = number
                self.state.keep_pace(gid, now, delay)
            permit = Permit(group, state.batch, state.needs_probe, policy, taken[0], sequence if policy else target,
                            correction.id if uses else None, charge, number, pending if self.across_runs else None)
            self._out[number] = _Dispatch(permit)
            return permit

    def _own(self, group: LimitGroup) -> bool:
        lock = self._locks.get(group.id)
        if lock is None:
            lock = self.state.lock_for(group)
            if not lock.acquire():
                return False
            try:
                self._go_on(group.id)
            except BaseException:
                lock.release()
                raise
            self._locks[group.id] = lock
        return True

    def _go_on(self, gid: str) -> None:
        """What an earlier part of this run, before it was resumed, left for this group. The distance to its
        latest send is kept, and with `across_runs` also the distance to the latest send of any other run."""
        if gid.startswith("site:"):
            previous = self.state.recover_site(gid[5:], self.clock.time())
            if previous is not None:
                self._hold(gid, *previous)
        latest = self.state.pace(gid) if self.across_runs else None
        if latest is not None:
            self._hold(gid, *latest)
        row = self.ledger.pace(self.run, gid)
        if row is None:
            return
        self._hold(gid, row["at"], row["delay"])
        if row["asked"]:
            self._delay[gid] = max(self._delay.get(gid, 0.0), row["asked"])
        if row["looked"] and self._passive(gid):
            self._gone[gid] = LOOKED

    def _hold(self, gid: str, at: float, delay: float) -> None:
        """Only the wall clock went on since that send. Should it have been set back, the whole distance is kept
        once more, and never a longer one."""
        delay = max(delay, self.tuning.delay)
        until = self.clock.monotonic() + min(delay, at + delay - self.clock.time())
        self._until[gid] = max(self._until.get(gid, until), until)

    def leaving(self, permit: Permit, gone: bool) -> None:
        """With `across_runs`: the request of this permit leaves now, or has left. Reserving it, a thread and
        a connection took their time before. The first word is for a crash in between; from the second one the
        distance counts. Both are on the disk while this run still holds the group."""
        now, tick = self.clock.time(), self.clock.monotonic()
        with self._guard:
            gid = permit.group.id
            self.state.keep_pace(gid, now, max(self.tuning.delay, self._delay.get(gid, 0.0)))
            self._last[gid] = tick
            if gone:
                self._unsent.pop(gid, None)

    def cancel_unsent(self, permit: Permit) -> None:
        """The worker stopped before writing any bytes. Never release a send in flight or an uncertain bill."""
        with self._guard:
            gid, pending = permit.group.id, permit.pending
            slot = self._out.get(permit.number)
            if (pending is None or permit.reservation is None or permit.charge is None
                    or self._unsent.get(gid) != permit.number or slot is None or slot.permit is not permit):
                raise RuntimeError("cannot cancel a dispatched request")
            # Release shared funds last. An interruption must never make a disputed unit available twice.
            self.ledger.cancel_unsent(self.run, permit.reservation, permit.charge, page_added=pending.page_added,
                                      sequence=pending.sequence, previous_pace=pending.run_pace)
            self.state.cancel_unsent(permit.charge, gid, pending.shared_pace, permit.correction)
            del self._out[permit.number]
            self._flying[gid] -= 1
            self._unsent.pop(gid)
            if permit.probe:
                self._probing.discard(gid)

    def _passive(self, gid: str) -> bool:
        held = self.state.check_for(gid)
        return held is not None and held.kind == "passive"

    def _leave(self, gid: str, reason: str) -> Refused:
        self._gone[gid] = reason
        return Refused("group", reason)

    def leave(self, group: LimitGroup, reason: str) -> None:
        """No more sends to this group in this run."""
        with self._guard:
            self._gone.setdefault(group.id, reason)

    def gone(self, group: LimitGroup) -> str | None:
        return self._gone.get(group.id)

    def lifts(self, permit: Permit) -> bool:
        """Would content in this answer end anything on record: refusals in a row, a rest, or an open check?"""
        with self._guard:
            state = self.state.group(permit.group.id)
            return not permit.policy and permit.batch == state.batch and (permit.probe or state.block_streak > 0)

    def verified(self, permit: Permit) -> None:
        """The page that a correction asked for has the expected content. The question is closed; whatever
        else restricts the group is not touched."""
        with self._guard:
            state = self.state.group(permit.group.id)
            state.block_streak = state.strikes = state.policy_strikes = 0       # it was an eligible probe
            state.needs_probe = state.dropped = False
            state.check_until = 0.0
            self.state.save(permit.group, state)
            self.state.close_checks(permit.group.id, "correction", self.clock.time())
            self.readmit(permit.group)

    def lookup_verified(self, permit: Permit) -> None:
        """The robots.txt that a correction asked for can be read. That ends the question about it, and the rest
        that this question caused. It is no evidence about pages: their strikes, refusals and checks stay."""
        with self._guard:
            gid, state = permit.group.id, self.state.group(permit.group.id)
            check = next(c.check for c in self.state.corrections() if c.id == permit.correction)
            if self.state.close_lookup(check, self.clock.time()):
                state.check_until, state.policy_strikes = 0.0, 0
                if not state.strikes and state.block_streak < self.tuning.block_streak:
                    state.needs_probe = state.dropped = False
                self.state.save(permit.group, state)
            self.readmit(permit.group)

    def readmit(self, group: LimitGroup) -> None:
        """After a bot check was passed or corrected. Every other restriction still applies."""
        with self._guard:
            if (self._gone.get(group.id) or "").endswith("bot_check_interactive"):
                del self._gone[group.id]

    def slow_down(self, group: LimitGroup, seconds: float) -> None:
        with self._guard:
            if group.id in self._site_delays and seconds > self._site_delays[group.id]:
                self.state.mark_site_send(group.id[5:], self.clock.time(), seconds)
                self._site_delays[group.id] = seconds
            self._delay[group.id] = max(self._delay.get(group.id, 0.0), seconds)
            self.ledger.slow_down(self.run, group.id, seconds)

    # ------------------------------------------------------------ after the answer

    def bill(self, permit: Permit, certain: bool) -> None:
        """Was the paid send charged for sure, or does nobody know?"""
        self.ledger.bill(permit.reservation, certain)
        if permit.charge is not None:
            self.state.bill(permit.charge, certain, self.clock.time())

    def received(self, permit: Permit) -> None:
        """Release a completed transport slot while a renderer waits for page content.

        A send and its spacing still count. A probe stays exclusive until observe().
        Ignore duplicate, foreign and late callbacks. An unsent reservation holds its slot.
        """
        with self._guard:
            gid, number = permit.group.id, permit.number
            slot = self._out.get(number)
            if (slot is None or slot.permit is not permit or slot.received
                    or self._unsent.get(gid) == number):
                return
            slot.received = True
            self._flying[gid] -= 1

    def observe(self, permit: Permit, signal: Signal, *, resume_at: float | None = None,
                kind: str | None = None, evidence: Mapping | None = None) -> Verdict:
        """Call it once, when it is settled what the answer is worth. `ok` is a success: a page that holds what
        the job asked for, or a robots.txt that lets a waiting page through. `unclear` is any other answer of
        that kind, and says nothing about the site.
        `resume_at` is the wall-clock time the site asked us to wait for, whatever the signal is.
        `kind` is passive or interactive, for a bot check, and `evidence` is what it was read from."""
        with self._guard:
            group, gid = permit.group, permit.group.id
            slot = self._out.get(permit.number)
            if slot is None or slot.permit is not permit:
                return Verdict()
            del self._out[permit.number]
            if not slot.received:
                self._flying[gid] -= 1
            if self._unsent.get(gid) == permit.number:      # it never left, or the connector did not say
                del self._unsent[gid]
            if permit.probe:
                self._probing.discard(gid)
            now, state = self.clock.time(), self.state.group(gid)
            if gid.startswith("site:"):
                self._site_answers[gid] = now
                if not self.across_runs and max(self.tuning.delay, self._delay.get(gid, 0.0)) > 0:
                    self._last[gid] = self.clock.monotonic()
                    self.ledger.observed_at(self.run, gid, now)
            late = permit.batch != state.batch      # sent before the latest rest began
            verdict = Verdict()
            if signal in {Signal.RATE_LIMITED, Signal.BLOCKED, Signal.BOT_CHECK} and resume_at is not None:
                state.provider_until = max(state.provider_until, resume_at)

            if signal is Signal.RATE_LIMITED:
                if resume_at is None:
                    state.local_until = max(state.local_until, now + self.tuning.default_rest)
                if not late:                        # one strike per batch, however many answers say it
                    if permit.policy:
                        state.policy_strikes += 1
                    else:
                        state.strikes += 1
                    if state.dropped or state.strikes + state.policy_strikes >= self.tuning.strikes:
                        self._drop(group, state, "rate_limited", now, verdict)
                    else:
                        self._rest(state)
                        verdict.events.append({"event": "rest", "group": group.label, "reason": "rate_limited",
                                               "until": state.until})
            elif signal is Signal.BOT_CHECK:
                kind, held = kind or "passive", self.state.check_for(gid)
                about = dict(job=self.job, target=permit.target, evidence=evidence, about="lookup" if permit.policy else "page")
                if late and held is not None:           # the same incident, seen by a request that was already out
                    self.state.add_observation(held, kind, now, **about)
                    if kind == "interactive" and self._gone.get(gid) == "dropped_bot_check_passive":
                        self._gone[gid] = "dropped_bot_check_interactive"
                else:                                   # a new one. It never takes an open question away
                    asked = "interactive" if held is not None and held.kind == "interactive" else kind
                    self.state.open_check(group, asked, now, seen=kind, **about)
                    self._drop(group, state, f"bot_check_{asked}", now, verdict)
            elif signal is Signal.BLOCKED and not permit.policy:
                state.block_streak += 1
                if gid not in self._gone and ((state.dropped and not late) or state.block_streak >= self.tuning.block_streak):
                    self._drop(group, state, "blocked", now, verdict)
            elif signal is Signal.OK and permit.correction is not None:
                pass                                    # an answer is not the content yet; see `verified`
            elif signal is Signal.OK and not late:
                if not permit.policy:
                    state.block_streak = 0
                    if permit.probe:
                        state.strikes = state.policy_strikes = 0
                        state.needs_probe = state.dropped = False
                        state.check_until = 0.0
                        self.state.close_checks(gid, "content", now)
                elif permit.probe and state.policy_strikes:
                    # A lookup clears the rest it caused itself, never a refusal of content.
                    state.policy_strikes = 0
                    if not state.strikes and state.block_streak < self.tuning.block_streak and self.state.check_for(gid) is None:
                        state.needs_probe = state.dropped = False
            elif permit.probe and not late and not permit.policy and self._passive(gid):
                # The one look at a site with an open passive check showed nothing. The rest is for another run.
                self._gone.setdefault(gid, LOOKED)
            self.state.save(group, state)
            return verdict

    @staticmethod
    def _rest(state) -> None:
        state.needs_probe = True
        state.batch += 1

    def _drop(self, group: LimitGroup, state, reason: str, now: float, verdict: Verdict) -> None:
        self._rest(state)
        state.dropped = True
        if reason.startswith("bot_check"):
            state.check_until = max(state.check_until, now + self.tuning.drop_rest)
        else:
            state.local_until = max(state.local_until, now + self.tuning.drop_rest)
        self._gone.setdefault(group.id, f"dropped_{reason}")
        verdict.events.append({"event": "drop", "group": group.label, "reason": reason, "until": state.until})

    def close(self) -> None:
        with self._guard:
            try:
                # An older answer cannot settle a later abandoned permit on the same site.
                pending = {item.permit.group.id for item in self._out.values()}
                times = {gid[5:]: (at, self._site_delays[gid])
                         for gid, at in self._site_answers.items() if gid in self._locks and gid not in pending}
                if times:
                    self.state.handoff_sites(times)
            finally:
                for lock in self._locks.values():
                    lock.release()
                self._locks.clear()
                self._site_answers.clear()
                self._site_delays.clear()
