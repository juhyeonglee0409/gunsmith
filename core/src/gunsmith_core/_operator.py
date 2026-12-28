"""Private: the only code that records what the operator decides. Every path here needs a terminal on
stdin. That guards against mistakes; it proves neither who is typing nor that anybody is."""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import __version__, site_waits
from .envelope import ProjectStorage
from .keys import BadUrl, LimitGroup, site_group
from .ledger import Ledger
from .state import BotCheck, Correction, SharedState, cost_subject, login_subject


class NeedsTerminal(RuntimeError):
    pass


def present() -> bool:
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except ValueError:                                  # closed
        return False


def _typed_yes(question: str) -> bool:
    if not present():
        raise NeedsTerminal("this needs a terminal; piped input is not an answer")
    print(f"{question} [yes/no] ", end="", flush=True)
    return sys.stdin.readline().strip().lower() == "yes"


def question(check: BotCheck) -> str:
    return f"{check.label} shows a bot check; {check.waiting} pages are waiting. Pass it?"


def ask(state: SharedState, check: BotCheck, now: float) -> None:
    """During a run. Only a typed `yes` or `no` is an answer; anything else leaves the question open."""
    if not present():
        raise NeedsTerminal("this needs a terminal; piped input is not an answer")
    print(f"{question(check)} [yes/no] ", end="", flush=True)
    typed = sys.stdin.readline().strip().lower()
    if typed in {"yes", "no"}:
        _answer(state, check, typed == "yes", now)


def _answer(state: SharedState, check: BotCheck, yes: bool, now: float) -> bool:
    with state._lock:
        return state._db.execute(
            "UPDATE checks SET state=?, answered=?, version=? WHERE id=? AND state IN ('open','declined','approved')",
            ("approved" if yes else "declined", now, __version__, check.id)).rowcount == 1


def decide(state: SharedState, check: BotCheck, yes: bool, now: float) -> bool:
    if yes and not _typed_yes(question(check)):
        return False
    if not present():
        raise NeedsTerminal("this needs a terminal; piped input is not an answer")
    return _answer(state, check, yes, now)


def confirm_login(state: SharedState, site: str, account: str, now: float) -> bool:
    if not _typed_yes(f"Collect from {site} with the account {account}? The site may suspend it."):
        return False
    return _confirm(state, "login", login_subject(site, account), None, None, None, now)


def confirm_cost(state: SharedState, project: str, job: str, group: str, ceiling: int, expires: float, until: str, now: float) -> bool:
    if not _typed_yes(f"Let {project}/{job} spend up to {ceiling / 1e6:g} until {until}, in all its runs together?"):
        return False
    return _confirm(state, "cost", cost_subject(project, job, group), ceiling, expires, group, now)


def _confirm(state: SharedState, kind: str, subject: str, ceiling, expires, group: str | None, now: float) -> bool:
    with state._lock:
        state._db.execute("INSERT INTO confirmations (kind, subject, ceiling, expires, recorded, grp, version) VALUES (?,?,?,?,?,?,?)",
                          (kind, subject, ceiling, expires, now, group, __version__))
    return True


def _in_use(state: SharedState, group_id: str) -> bool:
    """Is a run sending to this group right now? Then what it has in the air may still be answered."""
    lock = state.lock_for(LimitGroup(group_id, group_id))
    if not lock.acquire():
        return True
    lock.release()
    return False


def _justified(clean: Callable[[str], str]) -> list[str] | None:
    """A reason and where it can be checked, both typed and both needed."""
    answers = []
    for name, prompt in (("reason", "Reason: "), ("evidence", "Evidence, such as where you looked: ")):
        print(prompt, end="", flush=True)
        text = clean(sys.stdin.readline())
        if not text:
            print(f"\nno {name} was given")
            return None
        answers.append(text)
    return answers


def settle_charge(state: SharedState, number: int, amount: int, clean: Callable[[str], str], now: float) -> bool:
    """Say what an uncertain charge came to. Only that frees money, or lets the same confirmation pay again."""
    if not present():
        raise NeedsTerminal("this needs a terminal; piped input is not an answer")

    def find():
        row = next((c for c in state.open_charges() if c[0] == number), None)
        if row is None:
            raise NotPossible("no charge with this number is open; see `cost list`")
        if row[3] == "reserved" and _in_use(state, row[1]):
            raise NotPossible("a run is still waiting for this answer")
        if amount > row[2]:
            raise NotPossible("it cannot be more than what was reserved")
        return row
    row = find()
    print(f"Charge {number} on {state.labels().get(row[1], row[1])}: {row[2] / 1e6:g} reserved, {row[3]}\n"
          "Give the amount only from a bill or a statement of the provider.")
    answers = _justified(clean)
    if answers is None or not _typed_yes(f"Record that {amount / 1e6:g} was charged?"):
        return False
    with state._lock:
        state._db.execute("BEGIN IMMEDIATE")
        try:
            state._db.execute("INSERT INTO settlements (charge, reserved, settled, reason, reference, recorded, version) VALUES (?,?,?,?,?,?,?)",
                              (number, find()[2], amount, *answers, now, __version__))
            state._db.execute("UPDATE charges SET state='settled', amount=? WHERE id=?", (amount, number))
        except BaseException:
            state._db.execute("ROLLBACK")
            raise
        state._db.execute("COMMIT")
    return True


# ---------------------------------------------------------------- "this was no bot check"

class NotPossible(ValueError):
    """The correction is refused. Nothing was changed."""


@dataclass(frozen=True)
class Witness:
    """A project's own record that a page of this site was refused as an interactive check at that time."""
    job: str
    target: str
    url: str


def correctable(state: SharedState, group_id: str, occurrence: int) -> tuple[BotCheck, list[Correction]]:
    """The occurrence, and the earlier looks at it. One that is still to come, or is being made, comes first."""
    check = state.check_for(group_id)
    if check is None or check.id != occurrence:
        raise NotPossible("this is not the open occurrence of this group; see `bot-check list`")
    if check.kind != "interactive":
        raise NotPossible("a passive check asks nothing; `release` ends its rest")
    if check.state == "used":
        raise NotPossible("an approval of this occurrence was already used")
    earlier = state.corrections_of(check.id)
    if earlier and earlier[-1].state == "recorded":
        raise NotPossible("this occurrence was already corrected once")
    if earlier and earlier[-1].state == "claimed" and _in_use(state, group_id):
        raise NotPossible("a run is looking at it right now")
    return check, earlier


def _other_page(project: Path | None, page: str | None, check: BotCheck, job: str) -> Witness:
    """The page of an occurrence is gone. Another one that the same job still waits for, on the same site."""
    if project is None or page is None:
        raise NotPossible("its page is gone; name another waiting page of the same job with --project and --page")
    storage = ProjectStorage.references_in(project)
    waiting = Ledger.unfinished_in(project / "ledger.sqlite", job)
    for key, ref in storage.items():
        if page in (key, ref["url"]) and key in waiting:
            try:
                if check.group.startswith("site:") and site_group(ref["url"]).id != check.group:
                    continue
            except BadUrl:
                continue
            return Witness(job, key, ref["url"])
    raise NotPossible("this job does not wait for that page on this site")


def correct(state: SharedState, group_id: str, occurrence: int, *, project: Path | None, page: str | None,
            clean: Callable[[str], str], now: float) -> bool:
    """Record one mistake: this occurrence, this job, this page or robots.txt. Nothing is sent and nothing is
    approved. A look that settled nothing can be followed by one more, for new evidence."""
    if not present():
        raise NeedsTerminal("this needs a terminal; piped input is not an answer")
    if project is not None:
        ProjectStorage.check_owner(project, state)
    check, earlier = correctable(state, group_id, occurrence)
    lookup = check.about == "lookup" and bool(check.job and check.target)
    if lookup:
        if page is not None:
            raise NotPossible("this occurrence is about robots.txt, not about a page")
        about = Witness(check.job, check.target, str(check.evidence.get("lookup", "robots.txt")))
    elif earlier and (earlier[-1].result or "").startswith("absent/"):
        about = _other_page(project, page, check, earlier[-1].job)
    elif check.about == "deleted":
        raise NotPossible("the page of this occurrence was deleted; there is no page to look at again")
    elif check.job and check.target:
        ref = ProjectStorage.peek(project, check.target) if project else None
        about = Witness(check.job, check.target, ref["url"] if ref else f"page {check.target[:12]}")
        if page is not None and page not in (about.target, about.url):
            raise NotPossible("this occurrence is about another page")
    elif check.job:
        raise NotPossible("this record does not say whether it was about robots.txt or about a page that was deleted; there is nothing to look at again")
    else:
        raise NotPossible("this occurrence has no bound page")

    seen = datetime.fromtimestamp(check.opened, timezone.utc).isoformat(timespec="minutes")
    print(f"Occurrence {check.id} on {check.label}: {check.kind}, seen {seen}, {check.waiting} pages waiting, answer so far: {check.state}\n"
          f"Read from: {describe(check)}\n{'Lookup' if lookup else 'Page'}: {about.url}\n"
          + "".join(f"Looked at before: {c.result or 'interrupted'}\n" for c in earlier) +
          ("A correction says that this was no bot check. It sends nothing now. A later run that checks robots.txt\n"
           "will ask for it once, and goes on with the site only if it can be read and lets a waiting page through." if lookup else
           "A correction says that this was no bot check. It sends nothing now. A later run that may fetch this page\n"
           "anyway will do so once, and goes on with the site only if the page has the expected content."))
    answers = _justified(clean)
    if answers is None:
        return False
    plain = lambda text: " ".join(text.split()).casefold()
    if plain(answers[1]) in {plain(c.reference) for c in earlier}:
        print("\nthat evidence was given before; another look needs new evidence")
        return False
    if not _typed_yes("Record the correction?"):
        return False
    with state._lock:                                   # the occurrence may have changed while somebody typed
        state._db.execute("BEGIN IMMEDIATE")
        try:
            if [c.id for c in correctable(state, group_id, occurrence)[1]] != [c.id for c in earlier]:
                raise NotPossible("somebody else corrected it in the meantime")
            state._db.execute(
                "INSERT INTO corrections (check_id, grp, job, target, reason, reference, recorded, version, state, about, previous) "
                "VALUES (?,?,?,?,?,?,?,?,'recorded',?,?)",
                (check.id, check.group, about.job, about.target, *answers, now, __version__, "lookup" if lookup else "page", earlier[-1].id if earlier else None))
        except BaseException:
            state._db.execute("ROLLBACK")
            raise
        state._db.execute("COMMIT")
    return True


def describe(check: BotCheck) -> str:
    """What the occurrence was read from, in words that are safe to show anywhere."""
    e = check.evidence
    parts = [f"status {e['status']}"] if "status" in e else []
    parts += [e["signal"]] if e.get("signal") else []
    parts += ["mentions " + ", ".join(e["mentions"])] if e.get("mentions") else []
    return "; ".join(parts) or "not recorded"


def release(state: SharedState, group_id: str, label: str) -> bool:
    """End our own rest. What the site asked for, strikes, open checks and opt-outs all stay."""
    if not _typed_yes(f"End the local rest of {label}?"):
        return False
    with state._lock:
        db = state._db
        db.execute("BEGIN IMMEDIATE")
        try:
            changed = db.execute("UPDATE groups SET local_until=0, check_until=0 WHERE id=?", (group_id,)).rowcount
            if group_id.startswith("site:"):
                changed += db.execute("DELETE FROM site_waits WHERE site=? AND source='default'",
                                      (site_waits.key(group_id[5:]),)).rowcount
            db.execute("COMMIT")
            return changed > 0
        except BaseException:
            db.execute("ROLLBACK")
            raise
