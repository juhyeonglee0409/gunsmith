"""Try a local demo or manage operator state. Operator commands require GUNSMITH_PUBLIC_STATE_DIR."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import __version__, _operator
from .clock import Clock
from .connector import FAR, JobError
from .envelope import ProjectStorage
from .job import micros
from .keys import credential_group, site_group
from .secrets import MIN_SECRET, Scrubber, load_env, redact
from .state import SharedState, StateError, state_dir


def _find(state: SharedState, name: str) -> tuple[str, str]:
    """(id, label) of the group with this label or id. A credential group may share its label with another."""
    found = [(gid, label) for gid, label in state.labels().items() if name in (gid, label)]
    if len(found) != 1:
        raise SystemExit(f"{name}: {'no such group' if not found else 'several groups have this label; use the id'}")
    return found[0]


def _cleaner(env: Path | None):
    """What a person types must not bring a secret into the records."""
    hide = Scrubber({f"env{n}": v for n, v in enumerate(load_env(env).values()) if len(v) >= MIN_SECRET} if env else {})
    return lambda text: redact(hide.text(text))


def _list_costs(state: SharedState, now: float) -> None:
    """One line for each confirmation, and one for each charge whose answer is unknown."""
    labels, every = state.labels(), state.cost_confirmations()
    day = lambda at: datetime.fromtimestamp(min(at, FAR), timezone.utc).isoformat(timespec="minutes")
    latest = {}
    for a in every:
        latest[a.subject] = a.id
    for a in every:
        taken = state.amounts(confirmation=a.id)
        what = "recorded by a different version" if a.version != __version__ else "replaced" if latest[a.subject] != a.id else "ended" if a.expires <= now else "valid"
        sums = "\t".join(f"{name} {amount / 1e6:g}" for name, amount in {"ceiling": a.ceiling, **taken, "remaining": a.ceiling - sum(taken.values())}.items())
        print(f"confirmation {a.id}\t{labels.get(a.group, 'not used yet')}\t{what}\tuntil {day(a.expires)}\t{sums}")
    for number, group, amount, what, at, confirmation in state.open_charges():
        print(f"charge {number}\t{labels.get(group, group)}\t{what}\t{amount / 1e6:g}\tsince {day(at)}\t"
              + (f"confirmation {confirmation}" if confirmation else "the caller's own money"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gunsmith", description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    demo = commands.add_parser("demo", help="interrupt and resume a generated loopback catalog", allow_abbrev=False)
    demo.add_argument("--web", action="store_true", help="use the optional Scrapling connector")
    demo.add_argument("--keep", type=Path, metavar="NEW_ABSOLUTE_DIRECTORY",
                      help="save evidence in a new, resolved directory under an existing parent")
    confirm = commands.add_parser("confirm", help="record a confirmation").add_subparsers(dest="kind", required=True)
    login = confirm.add_parser("login")
    login.add_argument("--site", required=True)
    login.add_argument("--account", required=True)
    cost = confirm.add_parser("cost")
    cost.add_argument("--project", required=True)
    cost.add_argument("--job", required=True)
    where = cost.add_mutually_exclusive_group(required=True)
    where.add_argument("--credential", nargs=2, metavar=("PROVIDER", "ALIAS"))
    where.add_argument("--site")
    cost.add_argument("--ceiling", required=True)
    cost.add_argument("--hours", type=float, required=True, help="how long it is valid")
    checks = commands.add_parser("bot-check").add_subparsers(dest="action", required=True)
    checks.add_parser("list", help="needs no terminal")
    for name in ("approve", "decline"):
        checks.add_parser(name).add_argument("group")
    correct = checks.add_parser("correct", help="this occurrence was no bot check")
    correct.add_argument("group")
    correct.add_argument("occurrence", type=int, help="the number that `list` shows")
    correct.add_argument("--project", type=Path, help="the bound project folder")
    correct.add_argument("--page", help="a waiting page of the same job")
    correct.add_argument("--env", type=Path, help="a .env file whose values must not appear in what you type")
    costs = commands.add_parser("cost", help="what confirmations allow and what was spent").add_subparsers(dest="action", required=True)
    costs.add_parser("list", help="needs no terminal")
    settle = costs.add_parser("settle", help="say what an uncertain charge came to")
    settle.add_argument("charge", type=int, help="the number that `list` shows")
    settle.add_argument("--amount", required=True, help="what the provider charged; 0 when it did not")
    settle.add_argument("--env", type=Path, help="a .env file whose values must not appear in what you type")
    commands.add_parser("release", help="end a local rest").add_argument("group")
    args, extra = parser.parse_known_args(argv)
    if extra:
        if args.command == "demo":
            demo.error("only --web and --keep are accepted")
        parser.error("unrecognized arguments: " + " ".join(extra))

    if args.command == "demo":
        from .demo import main as run_demo
        return run_demo(args.web, args.keep)

    try:
        if args.command == "bot-check" and args.action == "correct" and args.project is not None:
            if not ProjectStorage._pair(args.project, state_dir()):
                raise StateError("expected an existing project with matching state")
        state, now = SharedState(), Clock().time()
    except StateError as exc:
        print(exc, file=sys.stderr)
        return 2
    try:
        if args.command == "bot-check" and args.action == "list":
            for check in state.checks():
                answer = {"open": "unanswered", "used": "approval used"}.get(check.state, check.state)
                note = "; no pass step is available yet" if check.state == "approved" else ""
                fix = state.correction_for(check.id)
                if fix is not None:
                    note += {"recorded": "; corrected, not looked at yet", "claimed": "; corrected, the look was interrupted"}.get(
                        fix.state, f"; corrected, but the look gave {fix.result}")
                print(f"{check.label}\t{check.id}\t{check.kind}\t{check.waiting} waiting\t{answer}{note}\t{_operator.describe(check)}")
            for s in state.suspects():
                print(f"{s.label}\t-\tunclear\t{s.pages} pages look alike\tnot held; the next run looks once\t{s.evidence.get('signal', '')}")
            return 0
        if args.command == "cost" and args.action == "list":
            _list_costs(state, now)
            return 0
        if args.command == "cost":
            done = _operator.settle_charge(state, args.charge, micros(args.amount), _cleaner(args.env), now)
        elif args.command == "bot-check" and args.action == "correct":
            gid, _ = _find(state, args.group)
            done = _operator.correct(state, gid, args.occurrence, project=args.project, page=args.page, clean=_cleaner(args.env), now=now)
            print("recorded; nothing was sent" if done else "nothing was changed")
            return 0 if done else 1
        elif args.command == "bot-check":
            gid, label = _find(state, args.group)
            check = state.check_for(gid)
            if check is None or check.kind != "interactive":
                raise SystemExit(f"{label}: no question is open")
            done = _operator.decide(state, check, args.action == "approve", now)
        elif args.command == "release":
            done = _operator.release(state, *_find(state, args.group))
        elif args.kind == "login":
            done = _operator.confirm_login(state, args.site, args.account, now)
        else:
            group = credential_group(*args.credential) if args.credential else site_group(args.site)
            expires = min(now + args.hours * 3600, FAR)
            until = datetime.fromtimestamp(expires, timezone.utc).isoformat(timespec="minutes")
            done = _operator.confirm_cost(state, args.project, args.job, group.id, micros(args.ceiling), expires, until, now)
        print("recorded" if done else "nothing was changed")
        return 0 if done else 1
    except _operator.NeedsTerminal as exc:
        print(exc, file=sys.stderr)
        return 2
    except (_operator.NotPossible, JobError, StateError) as exc:
        print(exc, file=sys.stderr)
        return 1
    finally:
        state.close()


if __name__ == "__main__":
    sys.exit(main())
