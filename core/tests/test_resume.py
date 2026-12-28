"""#6 #21 N4: a resumed run keeps its distance to what it sent before, whatever stopped it and whatever goes on
with it. The site's own log has the times."""

import time

import json
from harness import check, equal, main, test
from bench import Bench, FakeClock, child, default_connector, finished, killed, last_run, star, web_job
from fake_sites import Reply, Sites, detail
from fixture_connectors import FixtureWeb, OtherEngine
from gunsmith_core import runner
from gunsmith_core.keys import LimitGroup, site_group
from gunsmith_core.policy import Tuning

ok = lambda n, path: Reply(body=detail("T " + path))
pages = lambda sites, name, n, start=0: [f"{sites.url[name]}/{i}" for i in range(start, start + n)]
SLOW = "User-agent: *\nCrawl-delay: 30\n"


class Epoch(FakeClock):
    """Another process, whose monotonic clock began somewhere else."""

    def __init__(self, at, offset):
        super().__init__(at)
        self.offset = offset

    def monotonic(self):
        return self.now + self.offset


class stopped_after:
    """The run ends right after its nth answer, before it sends anything else."""

    def __init__(self, answers):
        self.answers = answers

    def __enter__(self):
        self.real, seen = runner.Run.handle, []

        def handle(run, *args):
            self.real(run, *args)
            seen.append(1)
            if len(seen) == self.answers:
                run.stop = "stopped"
        runner.Run.handle = handle

    def __exit__(self, *_):
        runner.Run.handle = self.real


def timed(clock, sites=ok):
    """A site that notes the moment of every arrival on the clock of the run."""
    at = []

    def site(n, path):
        at.append((path, round(clock[0].time(), 3)))
        return sites(n, path)
    return site, at


@test("#6 #21 N4: resumed at once, half way and later, on both engines, with another monotonic clock")
def _(tmp):
    engines = {"the same engine": (default_connector, default_connector), "to the second transport": (default_connector, OtherEngine), "and back": (OtherEngine, default_connector)}
    number = 0
    for name, (first, second) in engines.items():
        for down, wait in ((0.0, 1.0), (0.4, 0.6), (1.0, 0.0), (50.0, 0.0)):
            number += 1
            clock = [Epoch(1000.0, 7.0)]
            shop, at = timed(clock)
            with Sites(shop=shop) as s:
                job = web_job(pages(s, "shop", 3))
                b = Bench(tmp, f"p{number}", f"s{number}", clock=clock[0], delay=1.0)
                with stopped_after(1):
                    r = b.run(job, first())
                b.close()
                clock[0] = Epoch(clock[0].now + down, -900.0)
                b = Bench(tmp, f"p{number}", f"s{number}", clock=clock[0], delay=1.0)
                r = b.run(job, second(), resume=r.run)
                gaps = [round(y - x, 3) for (_, x), (_, y) in zip(at, at[1:])]
                equal(f"{name}, down for {down} s: waited, then the usual distance", ([round(x, 3) for x in clock[0].slept], gaps), ([x for x in (wait, 1.0) if x], [down + wait, 1.0]))
                equal("  arrivals and requests", (s.count("shop"), r.requests, r.outcomes), (3, 3, {"ok": 3}))


@test("#6 #13 N4: the longer distance that robots.txt asks for is kept too, before the lookup and after it")
def _(tmp):
    site = lambda n, p: Reply(body=SLOW) if p == "/robots.txt" else ok(n, p)
    for number, (answers, down) in enumerate(((1, 0.0), (1, 12.0), (2, 0.0), (2, 12.0), (2, 31.0))):
        clock = [Epoch(1000.0, 0.0)]
        shop, at = timed(clock, site)
        with Sites(shop=shop) as s:
            job = web_job(pages(s, "shop", 3))
            b = Bench(tmp, f"p{number}", f"s{number}", clock=clock[0], delay=1.0)
            with stopped_after(answers):
                r = b.run(job, robots_txt_obey=True, robots_parser=star)
            clock[0] = Epoch(clock[0].now + down, 5000.0)
            b = Bench(tmp, f"p{number}", f"s{number}", clock=clock[0], delay=1.0)
            r = b.run(job, resume=r.run, robots_parser=star)
            gaps = [round(y - x, 3) for (_, x), (_, y) in zip(at, at[1:])]
            equal(f"stopped after {'the lookup' if answers == 1 else 'a page'}, down for {down} s", (gaps[answers - 1], set(gaps[answers:] + gaps[:answers - 1])), (max(30.0, down), {30.0}))
            equal("  the lookup came first again", (at[answers][0], r.outcomes, r.requests, s.count("shop")), ("/robots.txt", {"ok": 3}, 5, 5))


@test("#13 #21 N4: two sites with one budget keep the longer distance of either")
def _(tmp):
    class Shared(type(default_connector())):
        def limit_group(self, target):
            return LimitGroup("shared:x", "shared")
    clock = [FakeClock(1000.0)]
    a, at = timed(clock, lambda n, p: Reply(body=SLOW) if p == "/robots.txt" else ok(n, p))
    z, also = timed(clock, lambda n, p: Reply(404) if p == "/robots.txt" else ok(n, p))
    with Sites(a=a, z=z) as s:
        job = web_job([s.url["a"] + "/0", s.url["z"] + "/0", s.url["z"] + "/1"])
        b = Bench(tmp, clock=clock[0], delay=1.0)
        with stopped_after(3):
            r = b.run(job, Shared(), robots_txt_obey=True, robots_parser=star)
        b.run(job, Shared(), resume=r.run, robots_parser=star)
        times = sorted(x for _, x in at + also)
        equal("the first one, which asked for it, was finished before; the second goes on at its distance", ([p for p, _ in at], [p for p, _ in also], [y - x for x, y in zip(times, times[1:])]),
              (["/robots.txt", "/0"], ["/robots.txt", "/robots.txt", "/0", "/1"], [30.0] * 5))


@test("#6 N4: a longer distance of the first part is waited out, and a clock that was set back does not make it longer")
def _(tmp):
    for number, (name, before, after, moved, expected) in enumerate((("slower before", 20.0, 1.0, 5.0, [15.0, 1.0]), ("slower now", 1.0, 20.0, 5.0, [15.0, 20.0]), ("the clock was set back an hour", 1.0, 1.0, -3600.0, [1.0, 1.0]))):
        with Sites(shop=ok) as s:
            job = web_job(pages(s, "shop", 3))
            b = Bench(tmp, f"p{number}", f"s{number}", clock=FakeClock(9000.0), delay=before)
            with stopped_after(1):
                r = b.run(job)
            b.clock.now += moved
            b.run(job, resume=r.run, tuning=Tuning(delay=after))
            equal(name, [round(x, 3) for x in b.clock.slept], expected)


@test("#6 #24 N4: a site that rests and a site that was not asked keep their own times")
def _(tmp):
    clock = [FakeClock(1000.0)]
    shop, at = timed(clock)
    free, other = timed(clock)
    with Sites(shop=shop, free=free) as s:
        job = web_job(pages(s, "shop", 2) + pages(s, "free", 2))
        b = Bench(tmp, clock=clock[0], delay=5.0, overall=1)
        with stopped_after(1):
            r = b.run(job)
        equal("before: one of them was asked", (len(at), len(other)), (1, 0))
        r = b.run(job, resume=r.run)
        equal("the other one goes on at once, this one after its distance", ([x for _, x in at], [x for _, x in other], r.outcomes), ([1000.0, 1005.0], [1000.0, 1005.0], {"ok": 4}))
    with Sites(shop=lambda n, p: Reply(429, headers={"Retry-After": "40"}) if n == 1 else ok(n, p)) as s:
        b = Bench(tmp, "q", "qs", clock=FakeClock(1000.0), delay=5.0, max_wait=0.0)
        job = web_job(pages(s, "shop", 2))
        r = b.run(job)
        b.run(job, resume=r.run, tuning=Tuning(delay=5.0))
        equal("a rest that lasts longer than the distance", b.clock.slept, [40.0, 5.0])


@test("#6 N4: the limits of the run still count over both parts")
def _(tmp):
    with Sites(shop=ok) as s:
        job = web_job(pages(s, "shop", 6), limits={"requests": 4})
        b = Bench(tmp, clock=FakeClock(1000.0), delay=30.0)
        with stopped_after(2):
            r = b.run(job)
        r = b.run(job, resume=r.run)
        equal("arrivals, requests, stop, waiting", (s.count("shop"), r.requests, r.stop, r.pending), (4, 4, "request_limit", 2))
        job = web_job(pages(s, "shop", 6), job="short", limits={"seconds": 50})
        s.clear()
        with stopped_after(1):
            r = b.run(job)
        r = b.run(job, resume=r.run)
        equal("a distance that does not fit the time that is left", (s.count("shop"), r.stop, r.pending), (2, "time_limit", 4))


@test("#6 #7 #21 N4: killed and resumed in a new process, with the production distance")
def _(tmp):
    with Sites(shop=ok, other=ok) as s:
        jobs = {"the same engine": ({}, {}), "the second transport": ({}, {"connector": "OtherEngine"}), "and back": ({"connector": "OtherEngine"}, {})}
        runs = {}
        for number, name in enumerate(jobs):            # side by side, each with a site of its own
            s.add(f"s{number}", ok)
            job = web_job(pages(s, f"s{number}", 3))
            runs[name] = (number, job, child(tmp, job, f"p{number}", f"t{number}", kill="sent:1", tuning={"delay": Tuning().delay}, **jobs[name][0]))
        check("all were killed", all([killed(process) for _, _, process in runs.values()]))
        parts = {name: child(tmp, job, f"p{number}", f"t{number}", resume=last_run(tmp, f"p{number}"), tuning={"delay": Tuning().delay}, **jobs[name][1]) for name, (number, job, _) in runs.items()}
        for name, process in parts.items():
            r, t = finished(process), s.times(f"s{runs[name][0]}")
            elapsed = s.gaps(f"s{runs[name][0]}")
            print("TIMING " + json.dumps({"case": name, "elapsed": elapsed, "clock_shift": s.clock_shift(),
                                           "wall": [y - x for x, y in zip(t, t[1:])]}))
            check(f"{name}: monotonic spacing", len(elapsed) == 3 and min(elapsed) >= 0.95, elapsed)
            gaps = [round(y - x, 3) for x, y in zip(t, t[1:])]
            check(f"{name}: no two arrivals closer than a second, less what the loopback varies: {gaps}", len(gaps) == 3 and min(gaps) >= 0.95, gaps)
            equal("  the page that was cut off is asked for again, and counted", (r["requests"], r["outcomes"]), (4, {"ok": 3}))


@test("#15 N4: the ledger names no site, and a deletion takes this along")
def _(tmp):
    from gunsmith_core.deletion import forget
    with Sites(shop=ok) as s:
        b = Bench(tmp)
        b.run(web_job(pages(s, "shop", 1)))
        host = s.url["shop"][7:]
        b.storage.ledger.settle_files()
        check("no name of the site", host.encode() not in (tmp / "p" / "ledger.sqlite").read_bytes())
        count = lambda: b.storage.ledger._one("SELECT COUNT(*) FROM paces")[0]
        before = count()
        forget(host, b.storage, b.state)
        equal("rows before and after", (before, count(), b.storage.ledger.pace(b.last.run, site_group(s.url["shop"]).id)), (1, 0, None))


@test("A delayed positive-delay site request still leaves a full interval after receipt")
def _(tmp):
    clock = FakeClock()
    starts, ends = [], []
    class Deferred(OtherEngine):
        def fetch(self, target, url, timeout):
            if not starts:
                clock.now += 0.12
            starts.append(clock.monotonic())
            result = super().fetch(target, url, timeout)
            clock.now += 0.12
            ends.append(clock.monotonic())
            return result
    with Sites(shop=ok) as s:
        b = Bench(tmp, delay=1.0, clock=clock)
        r = b.run(web_job(pages(s, "shop", 3)), Deferred())
        equal("all requests arrive", (len(starts),len(ends),s.count("shop"),r.requests), (3,3,3,3))
        check("observation precedes the next attempt by a full interval",
              all(current-previous >= 1 for current,previous in zip(starts[1:],ends)), (starts,ends))
        b.close()


main()
