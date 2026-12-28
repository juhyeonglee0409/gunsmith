"""The one entry point. A project or a translated prescription gives a job; the caller gives the grant,
the storage and the connector.

`Run` owns progress: what is offered for sending, what an answer means, what is durable. `drive` is the
plain driver for a connector that only fetches. An engine with its own loop uses the same Run.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import uuid
from collections import deque
from collections.abc import Callable, Mapping
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from functools import partial
from urllib.parse import unquote, urljoin, urlsplit

from . import __version__, _operator
from .checks import mark, mentions, unclear
from .clock import Clock
from .connector import WATCH, Answer, Connector, Evidence, Heard, Item, JobError, Target, read_signal, resume_time, stamp
from .envelope import ProjectStorage, read_records, trim
from .job import Grant, Job, SharedGrant, micros, read_job
from .keys import BadUrl, LimitGroup, Scope, digest, request_url, tidy_url
from .optout import OptOut
from .outcomes import Outcome, Signal
from .policy import LOOKED, Funds, Permit, Policy, Refused, Tuning, Wait
from .robots import ALLOW_ALL, RobotsGate, Rules
from .secrets import MissingSecret, Scrubber
from .state import SharedState

log = logging.getLogger("gunsmith_core")

SAME_SCREENS = 2        # pages of one site that look alike, and like no content, before the run stops asking for more


@dataclass
class Report:
    """Requests count durable budget reservations for this run, including earlier sessions.
    Transport counts cover outcomes observed by this invocation only. Timeouts and
    connection errors alone cannot establish whether the server saw an attempt.
    Site labels are for the operator.
    """
    run: str | None
    stop: str
    detail: str = ""
    outcomes: dict[str, int] = field(default_factory=dict)
    pending: int = 0
    requests: int = 0
    pages: int = 0
    spent: float = 0.0              # reserved for sends in all; `costs` says how much of it is certain
    sites: dict[str, dict] = field(default_factory=dict)
    output: str | None = None
    costs: dict = field(default_factory=dict)       # of a paid run: what is settled, reserved, uncertain and left
    transport: dict[str, int] = field(default_factory=dict)


@dataclass
class Work:
    """One target on its way through this run, or one robots lookup."""
    target: Target
    key: str | None
    group: LimitGroup
    url: str                        # changes with a redirect; holds placeholders, never a secret
    lookup: bool = False
    tries: int = 0                  # sends of the current URL
    redirects: int = 0
    hop: int = 0                    # which stored redirect `url` is; 0 is the target's own address
    not_before: float = 0.0
    last: str | None = None         # what the latest try failed with
    refused: bool = False           # a refusal that is already recorded
    pending_evidence: dict = field(default_factory=dict)


@dataclass
class Seen:
    """What a page gave, as far as it could be read."""
    items: list[Item] = field(default_factory=list)
    targets: list[Target] = field(default_factory=list)
    facts: dict = field(default_factory=dict)
    error: str | None = None
    incomplete: str | None = None       # valid rows, but a driver could not establish the requested extent


def run_job(data: Mapping, grant: Grant, connector: Connector, storage: ProjectStorage, *,
            state: SharedState | None = None, optout: OptOut | None = None, secrets: Mapping[str, str] | None = None,
            tuning: Tuning = Tuning(), clock: Clock | None = None, resume: str | None = None,
            robots_txt_obey: bool = False, robots_parser: Callable[[str], Rules] | None = None,
            may_contain_personal_data: bool = True, ask: bool = True, engine: Mapping | None = None) -> Report:
    """Run or resume one job. A job that breaks its grant is refused with nothing sent and nothing stored."""
    scrub = Scrubber({**connector.secrets, **(secrets or {})})
    try:
        if scrub.text(connector.name) != str(connector.name):
            raise JobError("secret_in_connector", "the name of the connector holds a declared secret")
        _no_secrets(data, scrub)
        job = read_job(data, grant, connector)
        if connector.paid and micros(grant.cost_per_request or 0) == 0:
            raise JobError("missing_cost", "a paid connector needs the cost of one request")
        for seed in connector.seeds(job):
            _group_of(connector, seed, scrub), connector.target_id(seed)
    except Exception as exc:                            # noqa: BLE001 - nothing was sent yet, so it is an invalid job
        seeds = data.get("seeds") if isinstance(data, Mapping) else None
        known = isinstance(exc, JobError)
        return Report(None, exc.reason if known else "invalid_job", scrub.text(exc.detail if known else f"{type(exc).__name__}: {exc}"),
                      pending=len(seeds) if isinstance(seeds, list) else 0)
    own_state = state is None
    storage.check_state(state)
    state = state or SharedState(storage.state_directory)
    try:
        run = Run(job, grant, connector, storage, state, optout or OptOut(), scrub,
                  tuning, clock or Clock(), RobotsGate(robots_txt_obey, robots_parser or connector.robots_parser), may_contain_personal_data, ask,
                  dict(engine or {"name": connector.name, "version": connector.version, "selected": "explicit connector"}))
        try:
            run.start(resume)
        except JobError as exc:
            return Report(resume, exc.reason, scrub.text(exc.detail))
        except Exception as exc:                        # noqa: BLE001
            _pass_on(exc, scrub)
        try:
            (connector.drive or drive)(run)
        except Exception as exc:                        # noqa: BLE001
            run.abandon()
            _pass_on(exc, scrub)
        except BaseException:
            run.abandon()
            raise
        return run.finish()
    finally:
        if own_state:
            state.close()


def _pass_on(exc: Exception, scrub: Scrubber) -> None:
    """Raise it again, without what must not be seen."""
    text = f"{type(exc).__name__}: {exc}"
    if scrub.text(text) != text:
        raise RuntimeError(scrub.text(text)) from None
    raise exc


def _group_of(connector: Connector, target: Target, scrub: Scrubber) -> LimitGroup:
    """The group is shared with other projects and shown to the operator. It is an identity, so a secret in
    it is refused, not replaced."""
    group = connector.limit_group(target)
    if not isinstance(group, LimitGroup) or not group.id or not group.label:
        raise JobError("missing_limit_group")
    if scrub.text(group.id) != group.id or scrub.text(group.label) != group.label:
        raise JobError("secret_in_connector", "a limit group holds a declared secret")
    return group


def _site_name(found: re.Match) -> str:
    """Only what is a letter is decoded, so that no encoded mark can end the name early."""
    return re.sub(r"(?:%[89A-Fa-f][0-9A-Fa-f])+", lambda m: unquote(m.group(0), errors="strict"), found.group(0))


def _join(base: str, place: str) -> str | None:
    """Where a redirect leads, byte for byte. In which charset it is written, nobody says, and nothing is guessed:
    another spelling would be another address. Only the name of a site is read, as UTF-8, as it is in a link."""
    try:
        sent = place.encode("latin-1")
    except UnicodeEncodeError:                          # from a connector that made letters of it
        sent = place.encode("utf-8", "replace")
    try:
        url = tidy_url("".join(chr(byte) if byte < 0x80 else f"%{byte:02X}" for byte in sent))
        return urljoin(base, re.sub(r"(?i)^(?:https?:)?//[^/?]*", _site_name, url))
    except ValueError:                                  # it only looks like an address
        return None


def _same_site(url: object, scope: Scope) -> bool:
    """Is this unusable address meant for a site that the job may visit?"""
    try:
        host = (urlsplit(str(url)).hostname or "").lower()
    except ValueError:
        return False
    return bool(host) and any(host == urlsplit(entry).hostname for entry in scope.entries)


def _number(value: object) -> int | None:
    """A count as a page may give it: a whole number, or one in text."""
    if isinstance(value, str) and value.strip().isdecimal():
        return int(value)
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _no_secrets(data: Mapping, scrub: Scrubber) -> None:
    """Names go into paths, headers and records, and take part in identities. A secret in one of them is
    refused, not replaced: a replaced name would be another job."""
    def clean(name, value):
        if scrub.text(value) != str(value):
            raise JobError("secret_in_job", f"{name} holds a declared secret")
    if not isinstance(data, Mapping):
        return
    for key, value in data.items():
        clean("a field name of the job", key)
        if key in {"version", "project", "job", "capability", "revisit"}:
            clean(key, value)
        for inner in value if key in {"scope", "limits", "expected", "options"} and isinstance(value, (list, Mapping)) else ():
            clean(f"an entry of {key}", inner)
    expected = data.get("expected")
    if isinstance(expected, Mapping) and isinstance(expected.get("fields"), list):
        for name in expected["fields"]:
            clean("an expected field", name)


def drive(run: "Run") -> None:
    """Send from a few threads; decide, read and write in this one."""
    with ThreadPoolExecutor(max_workers=run.tuning.overall) as pool:
        flying = {}
        while True:
            for work, permit, url in run.dispatch():
                flying[pool.submit(run.send, work, permit, url, run.timeout())] = (work, permit)
            if flying:
                done, _ = wait(flying, timeout=run.wake_in(), return_when=FIRST_COMPLETED)
                for future in done:
                    work, permit = flying.pop(future)
                    run.handle(work, permit, future)
            elif not run.idle() and not run.after_questions():
                return


class _NotSent(Exception):
    """Raised exclusively from the pre-write hook after connection setup."""


class Run:
    def __init__(self, job: Job, grant: Grant, connector: Connector, storage: ProjectStorage, state: SharedState,
                 optout: OptOut, scrub: Scrubber, tuning: Tuning, clock: Clock, robots: RobotsGate,
                 personal: bool, ask: bool, engine: dict):
        self.job, self.grant, self.connector, self.storage, self.state = job, grant, connector, storage, state
        if connector.minimum_delay:
            tuning = replace(tuning, delay=max(connector.minimum_delay, tuning.delay))
        self.optout, self.scrub, self.tuning, self.clock, self.robots = optout, scrub, tuning, clock, robots
        self.personal, self.ask, self.engine = personal, ask, engine
        self.ledger = storage.ledger
        self.job_key = digest("job", job.project, job.job)
        self.limits = dict(job.limits)
        self.cost = micros(grant.cost_per_request or 0) if connector.paid else 0
        self.stop: str | None = None
        self.queues: dict[str, deque[Work]] = {}
        self.waits: dict[str, tuple[str, float | None]] = {}
        self.left: list[tuple[Work, str]] = []          # stays for a later run, and why
        self.checked: dict[str, list[Work]] = {}        # refused by a bot check in this run
        self.groups: dict[str, LimitGroup] = {}
        self.looks: set[str] = set()
        self.counted = False                            # was the expected count compared with a whole list?
        self.closed: str | None = None                  # what the answer in hand has settled already

    # ------------------------------------------------------------ start

    def start(self, resume: str | None) -> None:
        now = self.clock.time()
        known = self.ledger.run(resume) if resume else None
        if resume and known is None:
            raise JobError("unknown_run", resume)
        if known and known["settings"]["job"] != self.job.fingerprint:
            raise JobError("job_changed", "a run is resumed with the job it was started with")
        self.id = resume or f"{stamp(now).replace(':', '').replace('-', '')}-{uuid.uuid4().hex[:8]}"
        self._lock = self.storage.run_lock(self.id)
        if not self._lock.acquire():
            raise JobError("run_in_use", self.id)
        try:
            self._open(known, now)
        except BaseException:
            if hasattr(self, "out"):
                self.out.close()
            if hasattr(self, "policy"):
                self.policy.close()
            self._lock.release()
            raise

    def _open(self, known: dict | None, now: float) -> None:
        pool = self.grant.binding(self.job) if isinstance(self.grant, SharedGrant) else None
        if known:
            if known["settings"].get("request_pool") != pool:
                raise JobError("job_changed", "a resume must keep its original request grant")
            if known["settings"].get("diagnostic_only", False) != self.connector.diagnostic_only:
                raise JobError("job_changed", "a resume cannot switch between diagnosis and content")
            for name in ("requests", "pages", "seconds"):
                self.limits[name] = min(self.limits[name], known["limits"][name])
            self.robots.enabled = known["settings"]["robots_txt_obey"]
            if self.robots.enabled and self.robots.parser is None:
                raise JobError("missing_robots_parser", "this run was started with the robots check on")
            self.ledger.reopen_run(self.id)
            self.ledger.interrupted(self.id)            # this run is locked, so nobody else is waiting for these
            self.state.interrupted(self.id)
        self._recover()
        if not known:
            settings = {"job": self.job.fingerprint, "robots_txt_obey": self.robots.enabled}
            if pool is not None:
                settings["request_pool"] = pool
            if self.connector.diagnostic_only:
                settings["diagnostic_only"] = True
            self.ledger.open_run(self.id, self.job_key, now, self.limits, settings)
        for row in self.ledger.only_here(self.job_key) if self.cost else ():
            self.ledger.link(row["id"], self.state.adopt(self.job_key, row["grp"], row["run"], row["amount"], row["at"]))
        self.used = (known["elapsed"], known["waited"]) if known else (0.0, 0.0)
        self.began, self.waited = self.clock.monotonic(), 0.0
        self.transport = {"responses": 0, "timeouts": 0, "other_errors": 0}
        self.policy = Policy(state=self.state, ledger=self.ledger, run=self.id, job=self.job_key, limits=self.limits,
                             scope=self.job.scope, tuning=self.tuning, clock=self.clock, allowance=self._allowance,
                             across_runs=self.connector.paced_across_runs)
        self.out = self.storage.open_output(self.job.job, self.id)
        self._enqueue(known is None)
        self.stop = self._not_allowed(now)
        self.out.append({
            "type": "header", "v": 1, "run": self.id, "resumed": known is not None, "project": self.job.project,
            "job": self.job.job, "job_version": 1, "core": __version__, "connector": self.connector.name,
            "connector_version": self.scrub.clean(self.connector.version), "engine": self.scrub.clean(self.engine), "limits": self._limits(),
            "robots_txt_obey": self.robots.enabled, "may_contain_personal_data": self.personal, "at": stamp(now)})
        self.out.flush()

    def _limits(self) -> dict:
        spend = self.limits["spend"]
        return self.limits | {"spend": None if spend is None else spend / 1e6}

    def _recover(self) -> None:
        """Bring the ledger up to what is durable in the project output. The opt-out list goes first,
        so that an older record cannot bring a deleted item back."""
        for path in self.storage.outputs(self.job.job):
            run = path.stem
            row = self.ledger.run(run)
            if row and row["closed"]:
                continue
            lock = self._lock if run == self.id else self.storage.run_lock(run)
            if not lock.acquire():
                continue                                # another process is writing it
            try:
                trim(path)
                pairs, settled = [], []
                for record in read_records(path):
                    kind = record["type"]
                    if kind in {"item", "source"} and not self._unwanted(record):
                        pairs.append((record["key"], record.get("source")))
                    elif kind == "target" and record["outcome"] in {"ok", "absent"} and record["key"] and self.storage.reference(record["key"]):
                        settled.append(record)
                self.ledger.recover_items(run, self.job_key, pairs)
                for record in settled:                  # written only after its items and children
                    self.ledger.settle(run, self.job_key, record["key"], record["outcome"], record["reason"])
                if row and run != self.id:              # read once; its missing footer still says it was interrupted
                    self.ledger.close_run(run, "interrupted")
            finally:
                if lock is not self._lock:
                    lock.release()

    def _unwanted(self, record: dict) -> bool:
        """Opted out by what it holds, by where it was read, or by the address that led there."""
        ref = self.storage.reference(record["source"]) if record.get("source") else None
        return self.optout.matches(record.get("data"), record.get("source_url"), self.storage.addresses(ref) if ref else None)

    def _enqueue(self, fresh: bool) -> None:
        seeds = [replace(t, revisit=self.job.revisit, role="seed") for t in self.connector.seeds(self.job)]
        keep = []
        for target in seeds:
            if self.optout.matches(target.url, dict(target.params)):
                self._opted_out(self._key(target), count=fresh)
            else:
                keep.append(target)
        self._register(keep, None)
        self.looks = {check.group for check in self.state.checks() if check.kind == "passive"}      # sites that get one look in this run
        if fresh:
            leftover = self.ledger.unfinished(self.job_key)
            self.ledger.register(self.id, self.job_key, [(key, "once") for key in leftover])
        for row in self.ledger.to_visit(self.id):
            self._take_up(row["key"], refused=row["outcome"] == "blocked")
        vain = self.ledger.fruitless(self.job_key) if self.looks else {}
        for gid in self.looks & self.queues.keys():     # one look a run must not always go to the page that shows nothing
            self.queues[gid] = deque(sorted(self.queues[gid], key=lambda work: vain.get(work.key, 0)))
        for correction in self.state.corrections():
            key, ref = correction.target, self.storage.reference(correction.target)
            if correction.version != __version__ or correction.state != "recorded" or correction.job != self.job_key or ref is None \
                    or any(w.key == key for q in self.queues.values() for w in q) or any(w.key == key for w, _ in self.left):
                continue
            row = self.ledger.visit(self.id, key)
            if row is not None and row["outcome"] not in {None, "ok", "absent"}:    # looked at earlier in this same run
                self._take_up(key, refused=True)
            elif ref["role"] == "list" and self.ledger.register(self.id, self.job_key, [(key, ref["revisit"])]):
                self._take_up(key, refused=False)       # a page of a list, which only the held site could have named again

    def _take_up(self, key: str, refused: bool) -> None:
        """Put a known target into the queue, where an earlier part of this run left it."""
        ref = self.storage.reference(key)
        if ref is None:
            return                                      # reported as pending without a reference
        target, at = Target(ref["url"], ref["revisit"], ref["role"], ref["params"]), self.ledger.sequence(self.id, key)
        if self.looks and not at["hop"] and self.connector.limit_group(target).id in self.looks:
            at |= self.ledger.moved_on(key) or {}       # nor always to an address that only leads elsewhere
        url = self.storage.addresses(ref)[at["hop"]]
        if self.optout.matches(target.url, url, dict(target.params)):
            self._opted_out(key, count=True)
            return
        work = Work(target, key, self.connector.limit_group(replace(target, url=url)), url, tries=at["tries"], redirects=at["redirects"],
                    hop=at["hop"], not_before=self._when(at["not_before"]), last=at["last"], refused=refused)
        if not self.job.scope.allows(self._real(url)):
            self.left.append((work, "out_of_scope"))    # kept for a job that may go there
            return
        work.group = self._group(replace(target, url=url))
        self._queue(work)

    def _real(self, url: str) -> str:
        try:
            return self.scrub.restore(url)
        except MissingSecret:
            return url

    def _when(self, wall: float) -> float:
        """A stored wall-clock time on this run's own clock."""
        return self.clock.monotonic() + wall - self.clock.time() if wall > self.clock.time() else 0.0

    def _remember(self, work: Work) -> None:
        """Where this request stands, so that a resumed run goes on instead of starting over."""
        ahead = work.not_before - self.clock.monotonic()
        self.ledger.save_sequence(self.id, self._sequence(work), tries=work.tries, redirects=work.redirects, hop=work.hop, last=work.last,
                                  not_before=self.clock.time() + ahead if ahead > 0 else 0.0)

    def _sequence(self, work: Work) -> str:
        return work.key or self._lookup_key(work.target.url)

    def _lookup_key(self, url: str) -> str:
        """The robots.txt that covers this address, as something this job asks for."""
        return digest("lookup", self.job.project, self.job.job, self.robots.lookup_url(url))

    def _group(self, target: Target) -> LimitGroup:
        group = _group_of(self.connector, target, self.scrub)
        return self.groups.setdefault(group.id, group)

    def _allowance(self, group: LimitGroup, now: float) -> Funds | str:
        """What this run may spend on the group right now, or why nothing. Asked before every paid send: since
        the last one the operator's confirmation may have ended, or another run may have lost an answer."""
        ceiling, grant = self.job.limits["spend"], self.grant.spend
        if ceiling == 0 or grant == 0:
            return Funds(0)
        confirmed = self.state.cost_confirmation(self.job.project, self.job.job, group.id, now)
        if grant is None and confirmed is None:
            return "needs_confirmation"
        lost = self.state.uncertain_since(self.job_key, group.id, self.id)
        if lost is not None and not (confirmed and confirmed.recorded > lost):
            return "billing_uncertain"                  # sending again could pay twice, and only the operator may risk that
        limit = float("inf") if ceiling is None else ceiling
        if grant is not None:                           # the caller's own money, which no confirmation is charged for
            return Funds(min(limit, micros(grant)))
        return Funds(limit, confirmed)                  # its sum is shared; the state counts it for everybody

    def _costs(self) -> dict:
        """What is settled, reserved and uncertain, for this run and for the confirmation of each budget."""
        def units(amounts):
            return {name: amount / 1e6 for name, amount in amounts.items()}
        found = []
        for group in self.groups.values():
            latest = self.state.latest_confirmation(self.job.project, self.job.job, group.id)
            if latest:
                taken = self.state.amounts(confirmation=latest.id)
                found.append({"group": group.label, "number": latest.id, "ends": stamp(latest.expires)}
                             | units({"ceiling": latest.ceiling, **taken, "remaining": latest.ceiling - sum(taken.values())}))
        return {"run": units(self.state.amounts(run=self.id)), "confirmations": found}

    def _not_allowed(self, now: float) -> str | None:
        """What the operator has to give before anything is sent."""
        if self.connector.login and not self.state.login_confirmed(*self.connector.login):
            return "needs_confirmation"
        if not self.cost:
            return None
        for group in self.groups.values():
            funds = self._allowance(group, now)
            if isinstance(funds, str):
                return funds
            allowed = funds.limit
            if funds.authority:
                allowed = min(allowed, funds.authority.ceiling - sum(self.state.amounts(confirmation=funds.authority.id).values()))
            self.limits["spend"] = allowed              # for the header; `_allowance` decides at each send
            if allowed <= 0:
                return "spend_limit"
        return None

    # ------------------------------------------------------------ identities

    def _key(self, target: Target) -> str:
        return digest("target", self.job.project, self.job.job, *self.scrub.clean(self.connector.target_id(target)))

    def _register(self, targets: list[Target], parent: str | None) -> list[tuple[str, Target]]:
        """Children are durable, reference first, before the page that listed them can be finished."""
        pairs = [(self._key(t), t) for t in targets]
        self.storage.remember((key, {"url": self.scrub.text(t.url), "revisit": t.revisit, "role": t.role,
                                     "params": self.scrub.clean(dict(t.params))}) for key, t in pairs)
        fresh = set(self.ledger.register(self.id, self.job_key, [(key, t.revisit) for key, t in pairs], parent))
        return [(key, t) for key, t in dict(pairs).items() if key in fresh]

    def _queue(self, work: Work, front: bool = False) -> None:
        queue = self.queues.setdefault(work.group.id, deque())
        (queue.appendleft if front else queue.append)(work)

    # ------------------------------------------------------------ before the send

    def elapsed(self) -> float:
        return self.used[0] + self.clock.monotonic() - self.began

    def timeout(self) -> float:
        return max(0.1, min(self.tuning.request_timeout, self.limits["seconds"] - self.elapsed()))

    def dispatch(self, limit: int | None = None) -> list[tuple[Work, Permit, str]]:
        """Pick up to `limit` sends for immediate dispatch."""
        ready = []
        self.waits.clear()
        for gid in list(self.queues):
            if self.stop or (limit is not None and len(ready) >= limit):
                break
            while self.queues.get(gid) and not self.stop and (limit is None or len(ready) < limit):
                if self.elapsed() >= self.limits["seconds"]:
                    self.stop = "time_limit"
                    break
                work = self._pick(gid)
                if work is None:
                    break
                try:
                    url = request_url(self.scrub.restore(work.url))
                except MissingSecret:
                    self._leave(work, "secret_required")
                    continue
                if work.tries > self.tuning.retries:    # the last try went out and the run ended before its answer
                    self.queues[gid].remove(work)
                    if work.lookup:
                        self._lookup_failed(work, "robots_unknown" if work.last in {None, "timeout", "connection"} else "robots_unreachable")
                    else:
                        self._settle(work, Outcome.FAILED, work.last or "no_answer", evidence={"sends": work.tries})
                    continue
                answer = self.policy.check(work.group, url, target=work.key, policy=work.lookup, cost=self.cost,
                                           in_scope=True if work.lookup and not work.redirects else None, sequence=self._sequence(work))
                if isinstance(answer, Permit):
                    self.queues[gid].remove(work)
                    work.tries += 1
                    ready.append((work, answer, url))
                elif isinstance(answer, Wait):
                    self.waits[gid] = (answer.why, answer.seconds)
                    break
                elif answer.level == "run":
                    self.stop = answer.reason
                elif answer.level == "group":
                    self._leave_group(gid, answer.reason)
                elif answer.level == "page":
                    self._leave(work, answer.reason)
                else:                                   # cannot happen for a target that passed its scope check
                    self._leave(work, answer.reason)
        self._save_time()
        return ready

    def send(self, work: Work, permit: Permit, url: str, timeout: float) -> Answer:
        """One send, in a thread of its own."""
        if not self.connector.paced_across_runs:
            return self.connector.fetch(work.target, url, timeout)
        token = WATCH.set(partial(self._leaving, permit))
        try:
            return self.connector.fetch(work.target, url, timeout)
        finally:
            WATCH.reset(token)

    def _leaving(self, permit: Permit, gone: bool) -> None:
        self.policy.leaving(permit, gone)
        if gone or permit.pending is None:
            return
        # DNS, TLS and the durable pre-send write can outlast either deadline. The charge already
        # covers this request. Recheck its original funding source without reserving a second time.
        funds = self._allowance(permit.group, self.clock.time())
        if self.elapsed() >= self.limits["seconds"]:
            raise _NotSent("time_limit")
        if isinstance(funds, str):
            raise _NotSent(funds)
        original = permit.pending.authority
        if funds.authority != original or (original is not None and self.clock.time() >= original.expires):
            raise _NotSent("needs_confirmation")

    def _pick(self, gid: str) -> Work | None:
        """The first target of the group that nothing but the policy can hold back."""
        now, soonest = self.clock.monotonic(), None
        # Only the robots path can remove entries while iterating.
        works = list(self.queues[gid]) if self.robots.enabled else self.queues[gid]
        only = self.policy.corrected(self.groups[gid])
        if only:                                        # the group is held for everything else
            mine = [w for w in works if (self._sequence(w) if w.lookup else self._lookup_key(w.url) if only.about == "lookup" else w.key) == only.target]
            if mine:
                works = [w for w in works if w in mine or (w.lookup and only.about == "page")]
        for work in works:
            if work.not_before > now:
                soonest = min(soonest or work.not_before, work.not_before)
                continue
            if self.robots.enabled and not work.lookup:
                state = self.robots.state(work.url)
                if state == "needed":
                    self.robots.loading(work.url)
                    lookup = Work(Target(self.robots.lookup_url(work.url), role="robots"), None, work.group,
                                  self.robots.lookup_url(work.url), lookup=True)
                    at = self.ledger.sequence(self.id, self._sequence(lookup))
                    lookup.tries, lookup.last, lookup.not_before = at["tries"], at["last"], self._when(at["not_before"])
                    self._queue(lookup, front=True)
                    if lookup.not_before > now:
                        return self._pick(gid)
                    return lookup
                if state == "loading":
                    continue
                refusal = self.robots.refusal(work.url, self._real(work.url))
                if refusal:
                    self.queues[gid].remove(work)
                    self._settle(work, Outcome.NOT_VERIFIABLE, refusal, sent=work.redirects > 0)
                    continue
            return work
        if self.queues[gid]:
            self.waits[gid] = ("backoff", soonest - now) if soonest is not None else ("lookup", None)
        return None

    def _leave(self, work: Work, reason: str) -> None:
        self.queues[work.group.id].remove(work)
        self.left.append((work, reason))

    def _leave_group(self, gid: str, reason: str) -> None:
        if reason == "group_in_use":
            self._event({"event": "stop", "group": self.groups[gid].label, "reason": reason})
        self.left += [(work, reason) for work in self.queues.pop(gid)]

    def wake_in(self) -> float | None:
        """How long to wait for an answer before looking again."""
        times = [seconds for _, seconds in self.waits.values() if seconds is not None]
        return min(max(0.001, min(times)), 3600.0) if times else None      # no lock takes a wait of centuries

    def idle(self) -> bool:
        """Nothing is out. Sleep until something may go, or say that nothing can in this run."""
        while self.waits and not self.stop:
            timed = {gid: wait for gid, wait in self.waits.items() if wait[1] is not None}
            if not timed:                               # these wait for a lookup that left the run with another site
                for gid in list(self.waits):
                    del self.waits[gid]
                    self._leave_group(gid, "robots_unsettled")
                continue
            gid, (why, seconds) = min(timed.items(), key=lambda w: w[1][1])
            counted = why != "pace"                     # spacing requests out is work, not waiting
            total = self.used[1] + self.waited + (seconds if counted else 0.0)
            if self.elapsed() + seconds >= self.limits["seconds"] or total > self.tuning.max_wait:
                del self.waits[gid]
                if why != "rest":
                    self.stop = "time_limit" if total <= self.tuning.max_wait else "wait_limit"
                    continue
                self._leave_group(gid, "resting")
                continue
            self.clock.sleep(seconds)
            if counted:
                self.waited += seconds
            return True
        return False

    def distrust(self, works: list[Work], reason: str) -> None:
        """The engine cannot vouch for its sends any more. Nothing goes out and nothing that came in is kept;
        these works were on their way and go on waiting."""
        self.stop = reason
        self.left += [(work, reason) for work in works]
        self._event({"event": "stop", "reason": reason})

    def _save_time(self) -> None:
        self.ledger.add_time(self.id, self.elapsed(), self.used[1] + self.waited)

    # ------------------------------------------------------------ after the answer

    def handle(self, work: Work, permit: Permit, result) -> None:
        """`result` is an Answer, or a future that holds one."""
        try:
            answer = result if isinstance(result, Answer) else result.result()
        except _NotSent as exc:
            self.policy.cancel_unsent(permit)
            work.tries -= 1
            self.stop = self.stop or str(exc)
            self.left.append((work, str(exc)))
            return
        except Exception as exc:                        # noqa: BLE001 - a connector fault, not a site's answer
            log.warning("connector error: %s", self.scrub.text(f"{type(exc).__name__}: {exc}"))
            self.transport["other_errors"] += 1
            self.policy.bill(permit, certain=False)
            self.policy.observe(permit, Signal.CLIENT_ERROR)
            if work.lookup:
                self._lookup_failed(work, "robots_unknown")
                self._lookup_corrected(work, permit, "callback_error")
            else:
                self._settle(work, Outcome.FAILED, "callback_error", evidence={"error": self._error(exc)}
                             | ({"correction": permit.correction} if permit.correction is not None else {}))
                self._end_correction(permit, Outcome.FAILED, "callback_error")
            if self.cost:
                self.stop = self.stop or "billing_uncertain"
            return
        bucket = "responses" if answer.status is not None else "timeouts" if answer.error == "timeout" else "other_errors"
        self.transport[bucket] += 1
        certain = answer.status is not None and answer.status < 500
        self.policy.bill(permit, certain)
        unpaid = bool(self.cost) and not certain        # the money may be gone; a second send could cost it again
        if unpaid:
            self.stop = self.stop or "billing_uncertain"
        self.closed = None
        try:
            if work.lookup:
                self._handle_lookup(work, permit, answer)
            else:
                self._handle_page(work, permit, answer, unpaid)
        except (OSError, sqlite3.Error):                # our own disk: nothing can be recorded any more
            raise
        except Exception as exc:                        # noqa: BLE001 - what one site sent ends one target, not the run
            log.warning("an answer could not be dealt with: %s", self._error(exc))
            self.policy.observe(permit, Signal.CLIENT_ERROR)
            if work.lookup:
                if self.robots.state(work.target.url) != "settled":
                    self._lookup_failed(work, "robots_unknown")
                self._lookup_corrected(work, permit, "callback_error")
            else:
                if self.closed != work.key:
                    self._settle(work, Outcome.FAILED, "callback_error", evidence={"status": answer.status, "error": self._error(exc)})
                self._end_correction(permit, Outcome.FAILED, "callback_error")

    def _handle_page(self, work: Work, permit: Permit, answer: Answer, unpaid: bool) -> None:
        seen = self._read(work, answer)
        heard = self._hear(answer, seen, permit)
        if heard.signal is not Signal.OK:               # else it is known only after the page was judged
            self._observe(permit, heard, answer)
        evidence = {"status": answer.status} | dict(heard.evidence) | ({"billing": "uncertain"} if unpaid else {})
        if permit.correction is not None:
            self._corrected(work, permit, answer, seen, heard, evidence | {"correction": permit.correction})
            return
        signal = heard.signal
        if signal is Signal.OK:
            self._judged(permit, self._content(work, answer, seen, evidence)[0])
        elif signal is Signal.REDIRECT:
            self._redirect(work, answer, evidence)
        elif signal is Signal.ABSENT:
            self._settle(work, Outcome.ABSENT, heard.reason, evidence=evidence | {"source": "target_absent"})
        elif signal is Signal.RATE_LIMITED:
            self._settle(work, Outcome.BLOCKED, "rate_limited", evidence=evidence)
            work.refused, work.tries = True, 0
            if not unpaid:
                self._remember(work)
                self._queue(work)                       # after the rest, if the group is still in the run
        elif signal in {Signal.BLOCKED, Signal.BOT_CHECK}:
            self._settle(work, Outcome.BLOCKED, heard.reason, evidence=evidence)
            if signal is Signal.BOT_CHECK:
                work.refused, work.tries = True, 0
                self.checked.setdefault(work.group.id, []).append(work)
        elif signal is Signal.UNCLEAR:
            self._settle(work, Outcome.NOT_VERIFIABLE, heard.reason, evidence=evidence)
            self._alike(work, heard)
        elif signal is Signal.CLIENT_ERROR:
            self._settle(work, Outcome.FAILED, heard.reason, evidence=evidence)
        elif unpaid:
            self._settle(work, Outcome.FAILED, "billing_uncertain", evidence=evidence | {"error": heard.reason})
        elif work.tries <= self.tuning.retries and self.policy.gone(work.group) != LOOKED:
            work.last = heard.reason
            self._back_off(work)
            if self.connector.diagnostic_only:
                # A one-request diagnosis can stop at the wait budget. Keep
                # the actual transient failure alongside the run's stop.
                retry = self.ledger.sequence(self.id, work.key)
                work.pending_evidence = evidence | {"retry_reason": heard.reason,
                                                    "retry_at": retry["not_before"],
                                                    "retries_left": self.tuning.retries - work.tries + 1}
        else:
            self._settle(work, Outcome.FAILED, heard.reason, evidence=evidence | {"sends": work.tries})

    def _judged(self, permit: Permit, outcome: Outcome) -> None:
        """Only what the job asked for tells that the site is well again. A page that lacks it tells nothing."""
        # A valid observation about rendering can satisfy a diagnostic job.
        # Only collection can demonstrate recovery of the requested content.
        content = outcome is Outcome.OK and not self.connector.diagnostic_only
        self.policy.observe(permit, Signal.OK if content else Signal.UNCLEAR)

    def _alike(self, work: Work, heard: Heard) -> None:
        """Different pages that all look like this same screen will not tell more by asking again. The rest of
        the site waits for another run, which looks once. Nothing is held: one good page ends it."""
        pages = self.state.add_suspect(work.group, heard.evidence["screen"], self.job_key, work.key, self.clock.time(), heard.evidence)
        if pages >= SAME_SCREENS and not self.policy.gone(work.group):
            self.policy.leave(work.group, "possible_bot_check")
            self._event({"event": "same_screen", "group": work.group.label, "count": pages, "screen": heard.evidence["screen"]})

    def _observe(self, permit: Permit, heard: Heard, answer: Answer) -> None:
        verdict = self.policy.observe(permit, heard.signal, kind=heard.kind, evidence={"status": answer.status} | dict(heard.evidence),
                                      resume_at=resume_time(answer, self.clock.time()))
        for event in verdict.events:
            self._event(event | {"until": stamp(event["until"])})

    def _back_off(self, work: Work) -> None:
        waits = self.tuning.retry_waits
        work.not_before = self.clock.monotonic() + waits[min(work.tries, len(waits)) - 1]
        self._remember(work)
        self._queue(work, front=True)

    def _corrected(self, work: Work, permit: Permit, answer: Answer, seen: Seen, heard: Heard, evidence: dict) -> None:
        """The answer to the one request that a correction allowed. Only the expected content ends the hold.
        Everything else keeps its own name, and nothing is sent again: no retry, no redirect."""
        signal, outcome, reason = heard.signal, None, None
        if signal is Signal.OK:
            outcome, reason = self._content(work, answer, seen, evidence)
            self._judged(permit, outcome)
        else:
            outcome, reason = {
                Signal.REDIRECT: (Outcome.NOT_VERIFIABLE, "redirect_not_followed"), Signal.ABSENT: (Outcome.ABSENT, heard.reason),
                Signal.UNCLEAR: (Outcome.NOT_VERIFIABLE, heard.reason),
                Signal.CLIENT_ERROR: (Outcome.FAILED, heard.reason), Signal.SERVER_ERROR: (Outcome.FAILED, heard.reason),
                Signal.RATE_LIMITED: (Outcome.BLOCKED, "rate_limited")}.get(signal, (Outcome.BLOCKED, heard.reason))
            self._settle(work, outcome, reason, evidence=evidence | ({"source": "target_absent"} if outcome is Outcome.ABSENT else {}))
            work.refused = True
            if signal is Signal.BOT_CHECK:
                self.checked.setdefault(work.group.id, []).append(work)
        self._end_correction(permit, outcome, reason)
        if outcome is Outcome.OK and not self.connector.diagnostic_only:
            self.policy.verified(permit)
            self._bring_back(work.group.id)

    def _end_correction(self, permit: Permit, outcome: Outcome, reason: str | None) -> None:
        """Every answer that was dealt with ends here. A correction that stays claimed means a crash."""
        if permit.correction is not None:
            self.state.finish_correction(permit.correction, f"{outcome.value}/{reason or 'content'}")

    def _bring_back(self, gid: str) -> bool:
        """The group is open again. What it left behind in this run goes back into the queue."""
        waiting = [w for w, _ in self.left if w.group.id == gid] + self.checked.pop(gid, [])
        self.left = [(w, reason) for w, reason in self.left if w.group.id != gid]
        for work in waiting:
            if work.lookup:
                self.robots.unsettled(work.target.url)
            else:
                self._queue(work)
        return bool(waiting)

    def _error(self, exc: BaseException) -> str:
        try:
            text = f"{type(exc).__name__}: {exc}"
        except Exception:                               # noqa: BLE001 - it cannot even say what it is
            text = type(exc).__name__
        return self.scrub.text(text)[:300]

    def _read(self, work: Work, answer: Answer) -> Seen:
        """Parse whatever came, on any status: only the parser can tell a check page from an ordinary one."""
        seen = Seen()
        if answer.status is None or 300 <= answer.status < 400 or not answer.body:
            return seen
        try:
            kind = self.connector.content_type(answer)
            if kind not in self.connector.content_types:
                seen.facts["content_type"] = kind
                return seen
            for thing in self.connector.parse(self.job, work.target, answer):
                if isinstance(thing, Item):
                    seen.items.append(thing)
                elif isinstance(thing, Target):
                    seen.targets.append(replace(thing, url=tidy_url(thing.url, answer.charset)))
                elif isinstance(thing, Evidence):
                    seen.facts.update(thing.facts)
                else:
                    raise TypeError(f"a parser yielded {type(thing).__name__}")
        except Exception as exc:                        # noqa: BLE001 - becomes this target's outcome
            seen.error = self._error(exc)
            log.warning("callback error: %s", seen.error)
        return seen

    def _hear(self, answer: Answer, seen: Seen, permit: Permit) -> Heard:
        """What the connector makes of the answer, in words that may be written down. One that fails is
        this target's outcome; what the site asked for is obeyed all the same."""
        try:
            heard = self.connector.signal(answer)
            if not isinstance(heard, Heard) or not isinstance(heard.signal, Signal):
                raise TypeError(f"signal returned {type(heard).__name__}")
        except Exception as exc:                        # noqa: BLE001
            seen.error = seen.error or self._error(exc)
            log.warning("callback error: %s", seen.error)
            heard = read_signal(answer)
            if heard.signal is Signal.ABSENT:           # the connector may know that this says nothing about the item
                heard = Heard(Signal.CLIENT_ERROR, "callback_error", evidence={"error": seen.error})
        if heard.signal in {Signal.ABSENT, Signal.OK} and self._is_page(answer):
            doubt = unclear(answer.text, lifts=heard.signal is Signal.OK and self.policy.lifts(permit))
            if doubt:                                   # neither a check nor content: nothing of it is kept or proves anything
                found = {"signal": doubt, "mentions": mentions(answer.text), "screen": mark(answer.text)} | ({"error": seen.error} if seen.error else {})
                heard = Heard(Signal.CLIENT_ERROR, "callback_error", None, found) if seen.error else Heard(Signal.UNCLEAR, "possible_bot_check", None, found)
        return Heard(heard.signal, None if heard.reason is None else self.scrub.text(heard.reason),
                     heard.kind if heard.kind in {"passive", "interactive"} else None, self.scrub.clean(dict(heard.evidence)))

    def _redirect(self, work: Work, answer: Answer, evidence: dict) -> None:
        place = answer.header("location")
        if not self.connector.follow_redirects:
            return self._settle(work, Outcome.NOT_VERIFIABLE, "provider_redirect", evidence=evidence)
        if not place:
            return self._settle(work, Outcome.NOT_VERIFIABLE, "redirect_without_location", evidence=evidence)
        url = _join(answer.url, place)
        if url is None:
            return self._settle(work, Outcome.NOT_VERIFIABLE, "redirect_unreadable", evidence=evidence)
        if not self.job.scope.allows(url):
            self._event({"event": "scope", "reason": "redirect_out_of_scope"})
            return self._settle(work, Outcome.NOT_VERIFIABLE, "redirect_out_of_scope", evidence=evidence)
        if self.optout.matches(url):
            return self._opted_out(work.key, count=True)
        if work.redirects >= self.tuning.max_redirects:
            return self._settle(work, Outcome.NOT_VERIFIABLE, "too_many_redirects", evidence=evidence)
        try:
            group = self._group(replace(work.target, url=url))      # the destination may be another site
        except Exception as exc:                        # noqa: BLE001 - a connector fault is this target's outcome
            return self._settle(work, Outcome.FAILED, "callback_error", evidence=evidence | {"error": self._error(exc)})
        work.group, work.url, work.redirects, work.tries = group, self.scrub.text(request_url(url)), work.redirects + 1, 0
        work.hop = self.storage.add_hop(work.key, work.url)
        self._remember(work)
        self._queue(work, front=True)

    # ------------------------------------------------------------ a page

    def _content(self, work: Work, answer: Answer, seen: Seen, evidence: dict) -> tuple[Outcome, str | None]:
        """Children first, then items, then the target's own record, then the ledger. Each step is on the
        disk before the next, so a crash at any point leaves a page that is visited again, never one that
        looks finished."""
        job = self.job
        valid = {name: 0 for name in job.fields}
        keep: dict[str, Item] = {}
        skipped, incomplete, missing = 0, 0, set()
        for item in seen.items:
            if self.optout.matches(dict(item.data)):
                skipped += 1
                continue
            gaps = {name for name in (*job.fields, *item.identity_fields) if item.data.get(name) in (None, "")}
            for name in job.fields:
                valid[name] += name not in gaps
            if gaps:                                    # counted, not kept: it would shut out a complete one later
                incomplete += 1
                missing.update(gaps)
                continue
            try:
                identity = self.scrub.clean(self.connector.item_id(item, work.target))
            except Exception as exc:                    # noqa: BLE001 - a connector fault is this target's outcome
                incomplete, seen.error = incomplete + 1, seen.error or self._error(exc)
                continue
            keep.setdefault(digest("item", job.project, job.job, *identity), item)

        listed: dict[str, Target] = {}
        outside = refused = unreadable = 0
        ends = True                                     # is every further page of this list within reach?
        for target in seen.targets:
            try:
                key = self._key(target)
                _group_of(self.connector, target, self.scrub)
                if target.revisit not in {"once", "every_run"} or target.role not in {"seed", "list", "detail"}:
                    raise ValueError("a target with an unknown role or revisit rule")
            except BadUrl:                              # mailto:, javascript: and the like, or a broken address
                broken = _same_site(target.url, job.scope)
                unreadable, outside, ends = unreadable + broken, outside + (not broken), ends and target.role != "list"
                continue
            except Exception as exc:                    # noqa: BLE001
                seen.error = seen.error or self._error(exc)
                continue
            if key in listed:
                continue
            if self.optout.matches(target.url, dict(target.params)):
                refused, ends = refused + 1, ends and target.role != "list"
                self._opted_out(key, count=True)
            elif not job.scope.allows(target.url):
                outside, ends = outside + 1, ends and target.role != "list"
            else:
                listed[key] = target
        if outside:
            self._event({"event": "scope", "reason": "link_out_of_scope", "count": outside})
        if unreadable:
            self._event({"event": "scope", "reason": "link_unreadable", "count": unreadable})
        fresh = self._register(list(listed.values()), work.key)

        safe, new = self.scrub.text(work.url), 0
        for key, item in keep.items():
            if not self.ledger.has_item(key):
                self.out.append({"type": "item", "run": self.id, "key": key, "source": work.key, "source_url": safe,
                                 "at": stamp(self.clock.time()), "data": self.scrub.clean(dict(item.data))})
                new += 1
            elif not self.ledger.has_source(key, work.key):
                self.out.append({"type": "source", "run": self.id, "key": key, "source": work.key, "source_url": safe})
        self.out.flush()

        rows = len(keep) + incomplete + skipped
        count, reported = rows + len(listed) + refused, _number(seen.facts.get("count"))
        outcome, reason = self._judge(work, seen, count, reported, missing, rows + len(seen.targets))
        if outcome is Outcome.OK and not ends:          # what it gave is kept, but the list was not read to its end
            outcome, reason = Outcome.NOT_VERIFIABLE, "next_page_out_of_reach"
        elif outcome is Outcome.OK and unreadable:
            outcome, reason = Outcome.NOT_VERIFIABLE, "link_unreadable"
        extra = self.scrub.clean(seen.facts)
        if seen.error:
            extra["error"] = seen.error
        if missing:
            extra["missing"] = sorted(missing)
        if outcome is Outcome.OK:
            self.state.clear_suspects(work.group.id)
        elif mentions(answer.text):
            extra["mentions"] = mentions(answer.text)   # for whoever looks into it; it decided nothing
        self._settle(work, outcome, reason, items=keep, evidence=evidence | extra, observed={
            "count": count, "rows": rows, "new_items": new, "targets": len(listed), "new_targets": len(fresh),
            "opted_out": skipped + refused, "out_of_scope": outside, "fields": valid} | ({} if reported is None else {"reported": reported}))
        for key, target in fresh:
            self._queue(Work(target, key, self._group(target), self.scrub.text(target.url)))
        return outcome, reason

    def _is_page(self, answer: Answer) -> bool:
        return (answer.header("content-type") or "text/html").split(";")[0].strip().lower() in {"text/html", "application/xhtml+xml"}

    def _judge(self, work: Work, seen: Seen, count: int, reported: int | None, missing: set[str], found: int) -> tuple[Outcome, str | None]:
        """Is this page what the job asked for? A right count does not make up for wrong fields, and what the
        page says it has does not make up for what could not be read. `count` is what was read."""
        if seen.error:
            return Outcome.FAILED, "callback_error"
        if "content_type" in seen.facts:
            return Outcome.NOT_VERIFIABLE, "unexpected_content_type" if seen.facts["content_type"] else "missing_content_type"
        if missing:
            return Outcome.NOT_VERIFIABLE, "missing_field"
        if seen.incomplete:
            return Outcome.NOT_VERIFIABLE, seen.incomplete
        if not found and not (self.job.empty_ok and seen.facts.get("list_found") and not seen.facts.get("more")):
            return Outcome.NOT_VERIFIABLE, "empty_result"
        if not found and reported:                      # it says that there is something
            return Outcome.NOT_VERIFIABLE, "count_mismatch"
        # The count is that of one whole list. A list that goes on elsewhere is not compared, and the footer says so.
        if self.job.count is not None and work.target.role == "seed" and not seen.facts.get("more"):
            self.counted = True
            if count != self.job.count:
                return Outcome.NOT_VERIFIABLE, "count_mismatch"
        return Outcome.OK, None if found else "verified_empty"

    # ------------------------------------------------------------ records

    def _event(self, event: dict) -> None:
        self.out.append({"type": "event", "run": self.id, "at": stamp(self.clock.time())} | event)

    def _record(self, work: Work, *, outcome: Outcome | None, reason: str | None, sent: bool, evidence: dict, observed: dict,
                remaining: str) -> None:
        self.out.append({
            "type": "target", "run": self.id, "key": work.key, "job": self.job.job, "job_version": 1, "role": work.target.role,
            "source": {"url": self.scrub.text(work.url), "params": self.scrub.clean(dict(work.target.params))}
            | ({"requested": self.scrub.text(work.target.url)} if work.redirects else {}),
            "attempted": sent, "expected": self.job.expected, "observed": observed, "evidence": evidence,
            "outcome": outcome.value if outcome else None, "state": "done" if outcome else "pending", "reason": reason,
            "remaining": remaining, "at": stamp(self.clock.time())})

    def _settle(self, work: Work, outcome: Outcome, reason: str | None, *, sent: bool = True, evidence: dict | None = None,
                observed: dict | None = None, items=()) -> None:
        self._record(work, outcome=outcome, reason=reason, sent=sent, evidence=evidence or {},
                     observed=observed or {"count": 0, "rows": 0, "fields": {name: 0 for name in self.job.fields}},
                     remaining="none" if outcome in {Outcome.OK, Outcome.ABSENT} else "retry")
        self.out.flush()
        self.ledger.settle(self.id, self.job_key, work.key, outcome.value, reason, items)
        self.closed = work.key

    def _opted_out(self, key: str, count: bool) -> None:
        """Counted, without anything that could name it."""
        self.storage.forget_references({key})
        self.ledger.opt_out(self.id, key, count)

    # ------------------------------------------------------------ robots

    def _handle_lookup(self, work: Work, permit: Permit, answer: Answer) -> None:
        """Never says anything about the page it was made for."""
        heard = read_signal(answer)
        signal, once = heard.signal, permit.correction is not None      # then no retry and no redirect
        if signal is Signal.BOT_CHECK:
            heard = replace(heard, evidence={**heard.evidence, "lookup": self.scrub.text(work.target.url)})
        if signal in {Signal.RATE_LIMITED, Signal.BOT_CHECK}:
            self._observe(permit, heard, answer)
            self.robots.unsettled(work.target.url)
            self.ledger.end_sequence(self.id, self._sequence(work))
            self._robots_event(answer, "unsettled" if signal is Signal.RATE_LIMITED else heard.reason)
            self._lookup_corrected(work, permit, heard.reason)
        elif signal is Signal.SERVER_ERROR:
            self.policy.observe(permit, signal)
            work.last = heard.reason
            if work.tries <= self.tuning.retries and not once:
                self._back_off(work)
            else:
                reason = "robots_unknown" if answer.status is None else "robots_unreachable"
                self._lookup_failed(work, reason, answer)
                self._lookup_corrected(work, permit, reason)
        elif signal is Signal.REDIRECT:
            self.policy.observe(permit, signal)
            url, group = _join(answer.url, answer.header("location") or ""), None
            if url and answer.header("location") and self.job.scope.allows(url) and work.redirects < self.tuning.max_redirects and not once:
                try:
                    group = self._group(replace(work.target, url=url))
                except Exception as exc:                # noqa: BLE001 - then the rules stay unknown
                    log.warning("callback error: %s", self._error(exc))
            if group:
                work.group, work.url, work.redirects, work.tries = group, request_url(url), work.redirects + 1, 0
                self._queue(work, front=True)
            else:
                self._lookup_failed(work, "robots_unknown", answer)
                self._lookup_corrected(work, permit, "redirect_not_followed")
        else:
            rules = ALLOW_ALL
            if signal is Signal.OK:
                try:
                    rules = self.robots.parser(answer.text)
                except Exception as exc:                # noqa: BLE001 - an unreadable file is an unknown answer
                    log.warning("robots.txt could not be read: %s", self._error(exc))
                    self.policy.observe(permit, Signal.REDIRECT)
                    self._lookup_failed(work, "robots_unknown", answer)
                    self._lookup_corrected(work, permit, "robots_unknown")
                    return
            waiting = [w for w in self._pages_behind(work) if rules.allows(self._real(w.url))]
            self.policy.observe(permit, Signal.OK if waiting else Signal.UNCLEAR)
            self.robots.settle(work.target.url, rules)
            self._ask_again(work)
            self.ledger.end_sequence(self.id, self._sequence(work))
            if rules.interval:
                self.policy.slow_down(self._group(work.target), rules.interval)
            self._robots_event(answer, "settled")
            self._lookup_corrected(work, permit, "settled")

    def _pages_behind(self, lookup: Work) -> list[Work]:
        """The pages that wait for this robots.txt and may be asked for if it lets them through. Whether this run
        has a page left to spend is another question (decision 076): it is asked before the send, and a page that
        was put aside for it counts as well as one that is still queued."""
        def may(work: Work) -> bool:
            try:
                url = self.scrub.restore(work.url)
            except MissingSecret:
                return False
            return self.job.scope.allows(url) and self.ledger.outstanding(self.id, work.key)     # an opted-out page is in no queue
        waiting = [w for queue in self.queues.values() for w in queue] + [w for w, _ in self.left]
        return [w for w in waiting if not w.lookup and self._lookup_key(w.url) == self._sequence(lookup) and may(w)]

    def _ask_again(self, lookup: Work) -> None:
        """Pages that were put aside for the page limit before the rules were known go back into the queue. What
        the rules deny is settled there without a send. The rest is put aside again, by the same limit."""
        left, self.left = self.left, []
        for page, reason in left:
            if reason == "page_limit" and not page.lookup and self._lookup_key(page.url) == self._sequence(lookup):
                self._queue(page)
            else:
                self.left.append((page, reason))

    def _lookup_corrected(self, work: Work, permit: Permit, result: str) -> None:
        """The answer to the one lookup that a correction allowed. The site is open again only when robots.txt
        can be read and lets a waiting page through. Otherwise the usual rules decide about the pages: what is
        disallowed or unknown is settled without a send, and what is unsettled goes on waiting."""
        if permit.correction is None:
            return
        self.ledger.end_sequence(self.id, self._sequence(work))
        mine = lambda w: not w.lookup and self._lookup_key(w.url) == self._sequence(work)
        opened = result == "settled" and any(self.robots.refusal(w.url, self._real(w.url)) is None for w in self._pages_behind(work))
        self.state.finish_correction(permit.correction, "robots/" + ("disallowed" if result == "settled" and not opened else result))
        if opened:
            self.policy.lookup_verified(permit)
            self._bring_back(permit.group.id)
        elif self.robots.state(work.target.url) == "settled":
            back = [w for w, _ in self.left if mine(w)]
            self.left = [(w, reason) for w, reason in self.left if not mine(w)]
            for page in back:
                self._queue(page)

    def _lookup_failed(self, work: Work, reason: str, answer: Answer | None = None) -> None:
        self.robots.deny(work.target.url, reason)
        self._robots_event(answer, reason)

    def _robots_event(self, answer: Answer | None, result: str | None) -> None:
        self._event({"event": "robots", "result": result, "status": answer.status if answer else None})

    # ------------------------------------------------------------ bot-check questions

    def after_questions(self) -> bool:
        """The other sites are done. Ask what is open, and pass what was approved. True when work came back."""
        came_back = False
        for gid, group in self.groups.items():
            check = self.state.check_for(gid)
            if check is None:
                continue
            waiting = [w for w, _ in self.left if w.group.id == gid and not w.lookup] + self.checked.get(gid, [])
            self.state.set_waiting(gid, len(waiting))
            if check.kind != "interactive":
                continue
            if check.state == "open" and self.ask and _operator.present() and not self.state.correction_for(check.id):
                _operator.ask(self.state, self.state.check_for(gid), self.clock.time())
                check = self.state.check_for(gid)
            if self.state.correction_for(check.id):     # the operator says that there is nothing to pass
                continue
            step = self.connector.pass_step
            if self.stop or check.state != "approved" or step is None or not self.state.claim(check, __version__):
                continue
            try:
                passed = step(group.label) is True
            except Exception as exc:                    # noqa: BLE001 - the approval is used up either way
                log.warning("pass step failed: %s", self._error(exc))
                passed = False
            if not passed:
                continue
            self.state.close_checks(gid, "pass", self.clock.time())
            self.policy.readmit(group)
            came_back = self._bring_back(gid) or came_back
        return came_back

    # ------------------------------------------------------------ end

    def finish(self) -> Report:
        """Say what is left and why. An empty queue is not a claim that the job is complete."""
        for gid in list(self.queues):
            self.left += [(work, self.stop or "not_reached") for work in self.queues.pop(gid)]
        reasons, stop = [], self.stop
        sites: dict[str, dict] = {}
        for work, reason in self.left:
            until = self.state.group(work.group.id).until
            site = sites.setdefault(work.group.label, {"reason": reason, "waiting": 0, "free_at": stamp(until) if until > self.clock.time() else None})
            if work.lookup or work.refused:             # the refused attempt has its record already
                continue
            if self.robots.enabled and self.robots.state(work.url) != "settled" and reason not in {"page_limit", "out_of_scope"}:
                reason = "robots_unsettled"
            site["waiting"] += 1
            reasons.append((work.key, reason))
            sent = bool(self.ledger.visit(self.id, work.key)["sends"])
            self._record(work, outcome=None, reason=reason, sent=sent, evidence=work.pending_evidence,
                         remaining="retry" if sent else "first_send",
                         observed={"count": 0, "rows": 0, "fields": {name: 0 for name in self.job.fields}})
        self.ledger.explain(self.id, reasons)
        if stop is None:
            left = {reason for _, reason in self.left}
            stop = "drained" if not left else "page_limit" if "page_limit" in left else left.pop() if left in ({"resting"}, {"out_of_scope"}) else "groups_unavailable"
        self._save_time()
        counts = self.ledger.counts(self.id)
        pending = counts.pop("pending", 0)
        used, costs = self.ledger.run(self.id), self._costs() if self.cost else {}
        if used["opted_out"]:
            counts["opted_out"] = used["opted_out"]
        self._event({"event": "stop", "reason": stop})
        self.out.append({"type": "footer", "run": self.id, "stop": stop, "outcomes": counts, "pending": pending,
                         "requests": used["requests"], "pages": used["pages"], "spent": used["spent"] / 1e6,
                         "job_items": self.ledger.item_count(self.job_key),
                         "count": {"expected": self.job.count, "compared": self.counted}, "seconds": round(self.elapsed(), 3),
                         "waited": round(self.used[1] + self.waited, 3), "at": stamp(self.clock.time())} | ({"costs": costs} if costs else {}))
        self.out.flush()
        self.ledger.close_run(self.id, stop)
        path = str(self.out.path)
        self.abandon()
        log.info("run %s: %s, outcomes %s, pending %d, requests %d", self.id, stop, counts, pending, used["requests"])
        return Report(self.id, stop, "", counts, pending, used["requests"], used["pages"], used["spent"] / 1e6, sites, path, costs, transport=self.transport.copy())

    def abandon(self) -> None:
        """Let go of the locks and the file. Without `finish` the output has no footer, which says so."""
        self.policy.close()
        self.out.close()
        self._lock.release()
