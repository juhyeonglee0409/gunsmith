"""F11. Jobs opt into a shared allowance. Never dispatch a final unit twice."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

from harness import check, equal, main, test
from bench import Bench, FakeClock, on_disk, star, web_job
from fixture_connectors import FixtureWeb
from gunsmith_core.connector import Answer
from gunsmith_core.job import Grant, SharedGrant, read_job
from gunsmith_core.keys import site_group
from gunsmith_core.optout import OptOut


BASE = "https://pool.invalid/"
GRANT = SharedGrant((BASE,), reference="fixture-shared-reference", project="demo",
                    jobs=("diagnose", "collect"), requests=3)


class Memory(FixtureWeb):
    def __init__(self):
        super().__init__()
        self.log = []

    def fetch(self, target, url, timeout):
        self.log.append(url)
        body = b"User-agent: *\nAllow: /\n" if url.endswith("/robots.txt") else b"<h1>Item</h1>"
        return Answer(url, 200, {}, body)


def job(name="diagnose", paths=("a",), **options):
    return web_job([BASE + p for p in paths], job=name, revisit="every_run", **options)


@test("F11: a narrow job cap, a shared ceiling, policy requests and opt-outs")
def _(tmp):
    web, b = Memory(), Bench(tmp, clock=FakeClock(), overall=1)
    grant = replace(GRANT, pages=2, requests=4)
    first = b.run(job(paths=("a", "b"), limits={"requests": 1}), web, grant)
    equal("job narrows its own allowance", (first.requests, first.stop), (1, "request_limit"))
    b.close()
    b = Bench(tmp, clock=FakeClock(), overall=1)
    second = b.run(job("collect", ("private", "c", "d")), web, grant,
                   optout=OptOut(["private"]), robots_txt_obey=True, robots_parser=star)
    equal("shared pages bind after restart", (second.requests, second.stop), (2, "page_limit"))
    equal("independent dispatch log", web.log, [BASE + p for p in ("a", "robots.txt", "c")])
    equal("one policy send left", b.storage.ledger.shared_usage(first.run),
          {"requests": 3, "remaining_requests": 1, "pages": 2, "remaining_pages": 0})
    last = b.run(job("collect", ("e",)), web, grant, robots_txt_obey=True, robots_parser=star)
    equal("policy request can use the last unit", (last.requests, web.log[-1]), (1, BASE + "robots.txt"))
    equal("last send visible from any member", b.storage.ledger.shared_usage(second.run)["remaining_requests"], 0)
    b.close()
    check("no caller reference persisted", grant.reference not in on_disk(tmp))


@test("F11: changing, dropping or attaching a grant is refused on resume")
def _(tmp):
    web, b = Memory(), Bench(tmp, clock=FakeClock())
    first = b.run(job(), web, GRANT)
    plain = Grant((BASE,), requests=1)
    for change in (plain, replace(GRANT, reference="different"), replace(GRANT, pages=1)):
        r = b.run(job(), web, change, resume=first.run)
        equal("no new identity on resume", (r.stop, r.requests), ("job_changed", 0))
    for change in (replace(GRANT, jobs=("diagnose",)), replace(GRANT, requests=4),
                   replace(GRANT, scope=(BASE, "https://elsewhere.invalid/"))):
        r = b.run(job(), web, change)
        equal("existing reference keeps its terms", (r.stop, r.requests), ("job_changed", 0))
    for bad in (replace(GRANT, project="other"), replace(GRANT, jobs=("other",))):
        equal("job outside caller grant", b.run(job(), web, bad).stop, "scope_exceeds_grant")
    equal("empty reference", b.run(job(), web, replace(GRANT, reference=" ")).stop, "invalid_job")
    equal("all denials precede dispatch", len(web.log), 1)
    same = b.run(job(), web, replace(GRANT, jobs=tuple(reversed(GRANT.jobs))), resume=first.run)
    equal("a legitimate resume does not send twice", (same.run, len(web.log)), (first.run, 1))
    ordinary = b.run(job(), web, plain)
    equal("cannot attach to an ordinary run", b.run(job(), web, GRANT, resume=ordinary.run).stop, "job_changed")
    equal("ordinary grant stays per run", (ordinary.requests, b.run(job(), web, plain).requests), (1, 1))
    equal("ordinary run has no shared allowance", b.storage.ledger.shared_usage(ordinary.run), None)
    equal("only the original reservation counts", b.storage.ledger.shared_usage(first.run)["requests"], 1)
    b.close()


@test("F11: independent writers compete for the same final request")
def _(tmp):
    # Two SQLite connections, two jobs, no transport locks in common.
    grant = replace(GRANT, requests=1)
    benches = [Bench(tmp), Bench(tmp)]
    for b, name in zip(benches, grant.jobs):
        member = read_job(job(name), grant, Memory())
        b.storage.ledger.open_run(name, name, 0, member.limits, {"request_pool": grant.binding(member)})
    start = Barrier(2)
    def race(pair):
        b, name = pair
        start.wait(timeout=5)
        return b.storage.ledger.reserve(name, name, None, name, page=False, cost=0,
                                        limits={"requests": 1, "pages": 1}, now=1)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(race, zip(benches, grant.jobs)))
    equal("one writer takes the unit", results.count((None,)), 1)
    equal("one writer is refused", results.count("request_limit"), 1)
    for b in benches:
        b.close()
    # Neither run closed. Simulate restart after reserving but before an answer.
    web, b = Memory(), Bench(tmp)
    equal("interrupted unit remains spent", b.storage.ledger.shared_usage("collect")["remaining_requests"], 0)
    again = b.run(job("collect"), web, grant)
    equal("reopening cannot duplicate a send", (again.stop, web.log), ("request_limit", []))
    b.close()


@test("A diagnostic job can finish without proving that content has recovered")
def _(tmp):
    class Content(Memory):
        def fetch(self, target, url, timeout):
            return replace(super().fetch(target, url, timeout), headers={"Content-Type": "text/html"})

    group = site_group(BASE)
    for probe in (False, True):
        b = Bench(tmp / str(probe), clock=FakeClock())
        state = b.state.group(group.id)
        state.block_streak, state.strikes, state.needs_probe = 1, int(probe), probe
        b.state.save(group, state)
        web = Content()
        web.diagnostic_only = True
        first = b.run(job(), web, GRANT)
        equal("diagnostic succeeded", first.outcomes, {"ok": 1})
        observed = b.state.group(group.id)
        equal("diagnosis preserves prior state", (observed.block_streak, observed.strikes, observed.needs_probe),
              (1, int(probe), probe))
        web.diagnostic_only = False
        equal("cannot convert on resume", b.run(job(), web, GRANT, resume=first.run).stop, "job_changed")
        second = b.run(job("collect"), web, GRANT)
        observed = b.state.group(group.id)
        equal("only actual content settles the site", (second.outcomes, observed.block_streak, observed.strikes,
              observed.needs_probe, len(web.log)), ({"ok": 1}, 0, 0, False, 2))
        web.diagnostic_only = True
        equal("reverse change also refused", b.run(job("collect"), web, GRANT, resume=second.run).stop, "job_changed")
        b.close()


if __name__ == "__main__":
    main()
