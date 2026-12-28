"""C1: rests, strikes, drops, budgets, scope and locks, against fake sites. The server log is the evidence."""

import json
import threading
import time
from collections import Counter
from email.utils import formatdate

from harness import check, equal, main, test
from bench import Bench, FakeClock, child, cli, finished, web_job
from fake_sites import Reply, Sites, detail, listing
from gunsmith_core.job import Grant
from gunsmith_core.keys import LimitGroup, Scope
from gunsmith_core.outcomes import Signal
from gunsmith_core.policy import Permit, Policy, Tuning

ok = lambda n, path: Reply(body=detail("T " + path))
pages = lambda sites, name, n, start=0: [f"{sites.url[name]}/{i}" for i in range(start, start + n)]


def kinds(bench, site_url, report=None):
    """How the targets of one site ended: outcome of the last record, or pending."""
    last = {r["key"]: r["outcome"] or "pending" for r in bench.records("target", report) if r["source"]["url"].startswith(site_url)}
    return dict(Counter(last.values()))


@test("Production defaults are those of section 2.4")
def _(tmp):
    t, g = Tuning(), Grant(("http://h.example/",))
    equal("delay, per group, overall", (t.delay, t.per_group, t.overall), (1.0, 2, 4))
    equal("rests", (t.default_rest, t.drop_rest, t.max_wait), (7200.0, 7200.0, 1800.0))
    equal("strikes, streak, retries, redirects", (t.strikes, t.block_streak, t.retries, t.max_redirects), (3, 5, 2, 5))
    check("retry waits grow", list(t.retry_waits) == sorted(t.retry_waits) and len(set(t.retry_waits)) > 1)
    equal("requests, pages, seconds, spend", (g.requests, g.pages, g.seconds, g.spend), (500, None, 3600.0, None))


@test("#1 429 twice, then well: only that site rests")
def _(tmp):
    with Sites(good=ok, tired=lambda n, p: Reply(429, headers={"Retry-After": "1"}) if n <= 2 else ok(n, p)) as s:
        b = Bench(tmp)
        r = b.run(web_job(pages(s, "good", 10) + pages(s, "tired", 10)))
        tired = s.times("tired")
        equal("outcomes", r.outcomes, {"ok": 20})
        equal("titles collected", len(b.titles()), 20)
        check("the good site was done before the rest ended", max(s.times("good")) < tired[2])
        check("nothing went out during the stated second", tired[2] - tired[1] >= 0.95, tired[2] - tired[1])
        equal("both answers were one strike", len([e for e in b.records("event") if e["event"] == "rest"]), 1)
        equal("requests, by core and by server", (r.requests, len(s.hits)), (22, 22))
        g = b.group(s, "tired")
        equal("the good probe reset the strikes", (g.strikes, g.needs_probe), (0, False))


@test("#1 two rests in a row, then well")
def _(tmp):
    with Sites(tired=lambda n, p: Reply(429, headers={"Retry-After": "1"}) if n <= 2 else ok(n, p)) as s:
        b = Bench(tmp, per_group=1)
        r = b.run(web_job(pages(s, "tired", 6)))
        equal("outcomes", r.outcomes, {"ok": 6})
        equal("rests", len([e for e in b.records("event") if e["event"] == "rest"]), 2)
        equal("requests at the server", s.count("tired"), 8)


@test("#2 always 429: dropped at the third rest")
def _(tmp):
    with Sites(good=ok, busy=lambda n, p: Reply(429, headers={"Retry-After": "1"})) as s:
        b = Bench(tmp)
        r = b.run(web_job(pages(s, "busy", 10) + pages(s, "good", 4)))
        t = s.times("busy")
        equal("requests at the busy site: two in flight, then two probes", len(t), 4)
        check("each probe waited the stated second", t[2] - t[1] >= 0.95 and t[3] - t[2] >= 0.95, [round(x - t[0], 2) for x in t])
        equal("events", [e["event"] for e in b.records("event") if "group" in e], ["rest", "rest", "drop"])
        equal("busy targets", kinds(b, s.url["busy"]), {"blocked": 4, "pending": 6})
        equal("good targets", kinds(b, s.url["good"]), {"ok": 4})
        equal("report", (r.outcomes, r.pending, r.stop), ({"ok": 4, "blocked": 4}, 6, "groups_unavailable"))
        check("no refused or waiting target is called absent", "absent" not in r.outcomes)


@test("#3 the next runs on a dropped site, with the production rests and a moved clock")
def _(tmp):
    with Sites(busy=lambda n, p: Reply(429, headers={"Retry-After": "60"})) as s:
        clock = FakeClock()
        b = Bench(tmp, clock=clock)
        job = web_job(pages(s, "busy", 10))
        b.run(job)
        equal("first run", (s.count("busy"), sum(clock.slept)), (4, 120.0))
        s.clear()
        r = b.run(job)
        equal("a run during the rest sends", s.count("busy"), 0)
        equal("and says why", (r.stop, r.pending), ("resting", 10))
        site = next(iter(r.sites.values()))
        check("and when the site is free again", site["free_at"] is not None, site)
        clock.now += 7199
        b.run(job, tuning=Tuning(delay=0.0, max_wait=0.0))
        equal("one second before the end", s.count("busy"), 0)
        clock.now += 2
        r = b.run(job)
        equal("after it: one request, then dropped again", (s.count("busy"), b.group(s, "busy").dropped), (1, True))
        equal("the new rest is again two hours", round(b.group(s, "busy").until - clock.now), 7200)
        equal("targets", kinds(b, s.url["busy"]), {"blocked": 1, "pending": 9})


@test("#4 always 403: dropped after five in a row")
def _(tmp):
    with Sites(shut=lambda n, p: Reply(403, detail("no"))) as s:
        clock = FakeClock()
        b = Bench(tmp, clock=clock)
        job = web_job(pages(s, "shut", 20))
        r = b.run(job)
        n = s.count("shut")
        check(f"five, plus at most one in flight: {n}", n in (5, 6))
        equal("targets", (r.outcomes, r.pending), ({"blocked": n}, 20 - n))
        s.clear()
        b.run(job)
        equal("during the rest", s.count("shut"), 0)
        clock.now += 7201
        b.run(job)
        equal("after it, one request", s.count("shut"), 1)
        clock.now += 7201
        s.add("shut2", ok)
        equal("still marked as dropped", b.group(s, "shut").dropped, True)


@test("#4 a good answer breaks the row, and the row survives a restart")
def _(tmp):
    with Sites(mixed=lambda n, p: Reply(403) if n % 5 else ok(n, p), shut=lambda n, p: Reply(403)) as s:
        b = Bench(tmp, per_group=1)
        r = b.run(web_job(pages(s, "mixed", 10)))
        equal("four refusals, one page, twice", (r.outcomes, r.stop), ({"blocked": 8, "ok": 2}, "drained"))
        b.run(web_job(pages(s, "shut", 3), job="one"))
        b.close()
        b = Bench(tmp, per_group=1)
        r = b.run(web_job(pages(s, "shut", 10, 3), job="two"))
        equal("three in one run, two in the next", (s.count("shut"), r.pending), (5, 8))


@test("#3 #4 a dropped site that refuses in another way is dropped again at once")
def _(tmp):
    with Sites(shut=lambda n, p: Reply(403) if n <= 5 else Reply(429, headers={"Retry-After": "10"})) as s:
        clock = FakeClock()
        b = Bench(tmp, clock=clock, per_group=1)
        b.run(web_job(pages(s, "shut", 20)))
        clock.now += 7201
        r = b.run(web_job(pages(s, "shut", 20)))
        g = b.group(s, "shut")
        equal("one request after the drop, though it is only the first strike", (s.count("shut"), g.strikes), (6, 1))
        equal("and two more hours of rest", (g.dropped, round(g.until - clock.now)), (True, 7200))


@test("#24 an answer from before a refusal ends neither the row of blocks nor a bot check")
def _(tmp):
    group = LimitGroup("site:x.example", "x.example")
    b = Bench(tmp, clock=FakeClock())
    b.storage.ledger.open_run("r", "j", b.clock.now, {}, {})
    policy = Policy(state=b.state, ledger=b.storage.ledger, run="r", job="j", limits={"requests": 99, "pages": 99, "spend": None},
                    scope=Scope(["http://x.example/"]), tuning=Tuning(delay=0.0), clock=b.clock)
    send = lambda: policy.check(group, "http://x.example/", target=None)
    for _ in range(3):
        policy.observe(send(), Signal.BLOCKED)
    early, checked = send(), send()
    policy.observe(checked, Signal.BOT_CHECK, kind="interactive")
    policy.observe(early, Signal.OK)
    equal("row of blocks", b.state.group(group.id).block_streak, 3)
    check("the question is still open", b.state.check_for(group.id) is not None and b.state.check_for(group.id).state == "open")
    policy.close()


@test("#5 what each status means")
def _(tmp):
    codes = {"/404": 404, "/410": 410}
    with Sites(gone=lambda n, p: Reply(codes[p]), shaky=lambda n, p: Reply(500) if n <= 2 else ok(n, p),
               full=lambda n, p: Reply(503, headers={"Retry-After": "1"}) if n == 1 else ok(n, p),
               refuse=lambda n, p: Reply(int(p[1:])), odd=lambda n, p: Reply(int(p[1:])),
               broken=lambda n, p: Reply(500), dead=lambda n, p: Reply(drop=True), slow=lambda n, p: Reply(body=detail("x"), delay=0.6)) as s:
        # Exercise the real short deadline only on the endpoint meant to time out.
        # A connection failure before the first byte is a counted attempt, not an arrival.
        b = Bench(tmp)
        u = s.url
        r = b.run(web_job([u["gone"] + "/404", u["gone"] + "/410", u["shaky"] + "/a", u["full"] + "/a", *(f"{u['refuse']}/{c}" for c in (401, 403, 407, 451)),
                           *(f"{u['odd']}/{c}" for c in (400, 405, 422)), u["broken"] + "/a", u["dead"] + "/a"]))
        with_timeout = Bench(tmp, name="deadline", state="isolated", request_timeout=0.2)
        slow = with_timeout.run(web_job(u["slow"] + "/a"))
        results = b.records("target") + with_timeout.records("target")
        measured = {"normal_attempts": r.requests, "deadline_attempts": slow.requests,
                    "normal_hits": len(s.hits)-s.count("slow"), "deadline_hits": s.count("slow"),
                    "normal_observed": r.transport, "deadline_observed": slow.transport}
        print("COUNTS " + json.dumps(measured))
        equal("ordinary status attempts and receipts", (measured["normal_attempts"], measured["normal_hits"]), (20,20))
        equal("slow transport attempts, receipts and timeouts", (slow.requests,s.count("slow"),slow.transport["timeouts"]), (3,3,3))
        with_timeout.close()
        last = {x["source"]["url"].replace(u[name], name): x for x in results for name in u if x["source"]["url"].startswith(u[name] + "/")}
        say = lambda k: (last[k]["outcome"], last[k]["reason"], last[k]["evidence"].get("status"))
        for code in (404, 410):
            equal(f"{code}", say(f"gone/{code}"), ("absent", "not_found", code))
        equal("an absence names its source", last["gone/404"]["evidence"]["source"], "target_absent")
        equal("500, 500, 200", (say("shaky/a"), s.count("shaky")), (("ok", None, 200), 3))
        equal("503, then 200 after the stated rest", (say("full/a")[0], s.count("full")), ("ok", 2))
        t = s.times("full")
        check("503 rested like a 429", t[1] - t[0] >= 0.95, t[1] - t[0])
        for code in (401, 403, 407, 451):
            equal(f"{code}: blocked, one request", (say(f"refuse/{code}"), s.count("refuse", f"/{code}")), (("blocked", "refused", code), 1))
        for code in (400, 405, 422):
            equal(f"{code}: failed, one request", (say(f"odd/{code}"), s.count("odd", f"/{code}")), (("failed", "client_error", code), 1))
        equal("500 for ever: three requests", (say("broken/a"), s.count("broken")), (("failed", "server_error", 500), 3))
        equal("connection closed: three requests", (say("dead/a"), s.count("dead")), (("failed", "connection", None), 3))
        equal("too slow: three requests", (say("slow/a"), s.count("slow")), (("failed", "timeout", None), 3))
        equal("requests, by core and by server", r.requests + slow.requests, len(s.hits))


@test("A pre-write timeout counts toward the grant without fabricating a receipt")
def _(tmp):
    from fixture_connectors import OtherEngine
    from gunsmith_core.connector import Answer

    class Delayed(OtherEngine):
        first = True
        def fetch(self, target, url, timeout):
            if self.first:
                self.first = False
                return Answer(url, None, error="timeout")
            return super().fetch(target, url, timeout)

    with Sites(local=ok) as s:
        b = Bench(tmp)
        job = web_job(s.url["local"]+"/one")
        r = b.run(job, Delayed(), grant=Grant(tuple(job["scope"]), requests=2))
        print("COUNTS " + json.dumps({"prewrite_attempts": r.requests, "prewrite_hits": len(s.hits),
                                      "prewrite_observed": r.transport}))
        equal("the ledger still limits retries", (b.storage.ledger.run(r.run)["requests"], r.requests), (2,2))
        equal("one actual arrival, one result", (len(s.hits),r.outcomes), (1,{"ok":1}))
        equal("one timeout and one response", r.transport, {"responses":1,"timeouts":1,"other_errors":0})
        b.close()


@test("#6 a request limit is exact, and the next run goes on")
def _(tmp):
    with Sites(shop=ok) as s:
        b = Bench(tmp)
        seeds = pages(s, "shop", 60)
        r = b.run(web_job(seeds, limits={"requests": 25}))
        equal("first run", (s.count("shop"), r.requests, r.outcomes, r.pending, r.stop), (25, 25, {"ok": 25}, 35, "request_limit"))
        s.clear()
        r = b.run(web_job(seeds, limits={"requests": 100}))
        equal("second run", (s.count("shop"), r.requests, r.outcomes, r.pending, r.stop), (35, 35, {"ok": 35}, 0, "drained"))
        equal("every page once", (len(b.titles()), len(set(b.titles()))), (60, 60))


@test("#6 a time limit stops the run")
def _(tmp):
    with Sites(shop=lambda n, p: Reply(body=detail(p), delay=0.05)) as s:
        b = Bench(tmp)
        began = time.monotonic()
        r = b.run(web_job(pages(s, "shop", 60), limits={"seconds": 0.5}))
        took = time.monotonic() - began
        check(f"it ended after {took:.2f} s", 0.45 <= took < 1.0)
        equal("stop", r.stop, "time_limit")
        equal("the rest is pending", r.pending, 60 - r.outcomes["ok"])
        equal("core and server agree", r.requests, s.count("shop"))


@test("Pages and requests are counted apart, at most 2 per site and 4 in all, one delay apart")
def _(tmp):
    slow = lambda n, p: Reply(body=detail(p), delay=0.03)
    with Sites(a=slow, b=slow, c=slow, flaky=lambda n, p: Reply(500) if n in (1, 2) else ok(n, p), spaced=ok) as s:
        b = Bench(tmp)
        b.run(web_job(pages(s, "a", 8) + pages(s, "b", 8) + pages(s, "c", 8)))
        equal("most at once per site", [s.peak[x] for x in "abc"], [2, 2, 2])
        equal("most at once in all", s.peak["all"], 4)
        b2 = Bench(tmp, "q", per_group=1)
        r = b2.run(web_job(pages(s, "flaky", 9), limits={"pages": 3, "requests": 50}))
        equal("three pages took five requests", (r.pages, r.requests, s.count("flaky"), r.pending, r.stop), (3, 5, 5, 6, "page_limit"))
        clock = FakeClock()                             # exact, however busy the machine is
        Bench(tmp, "r", delay=0.1, clock=clock).run(web_job(pages(s, "spaced", 5)))
        equal("requests to one site are a delay apart", [round(x, 6) for x in clock.slept], [0.1] * 4)
        s.clear()
        Bench(tmp, "t", delay=0.1).run(web_job(pages(s, "spaced", 5)))
        t = s.times("spaced")
        check("and the server hears them spread out", t[-1] - t[0] >= 0.3, [round(y - x, 3) for x, y in zip(t, t[1:])])


@test("Waiting: at most the allowance, then stop and say when")
def _(tmp):
    with Sites(busy=lambda n, p: Reply(429, headers={"Retry-After": "1000"}), good=ok) as s:
        clock = FakeClock()
        b = Bench(tmp, clock=clock, per_group=1)
        r = b.run(web_job(pages(s, "busy", 3) + pages(s, "good", 3)))
        equal("it waited once, not twice", (clock.slept, s.count("busy")), ([1000.0], 2))
        equal("the other site was finished", kinds(b, s.url["good"]), {"ok": 3})
        equal("stop", r.stop, "resting")
        equal("the deadline is kept for others", round(b.group(s, "busy").provider_until - clock.now), 1000)


@test("#9 nothing outside the scope is requested")
def _(tmp):
    out = {}
    links = lambda: listing(["/in/1", out["url"] + "/x", "//" + out["url"][7:] + "/y", "/in/../../admin", "/inside", "mailto:a@b.example", "javascript:x()", "/in/2"])
    moves = {"/in/away": lambda: out["url"] + "/z", "/in/up": lambda: "/admin", "/in/near": lambda: "/in/1"}

    def shop(n, path):
        if path == "/in":
            return Reply(body=links())
        if path in moves:
            return Reply(302, headers={"Location": moves[path]()})
        if path.startswith("/in/hop"):
            k = int(path[7:])
            return Reply(302, headers={"Location": f"/in/hop{k - 1}"}) if k else Reply(body=detail("end"))
        return ok(n, path)
    with Sites(shop=shop, other=ok) as s:
        out["url"] = s.url["other"]
        b, base = Bench(tmp), s.url["shop"] + "/in"
        r = b.run(web_job(base, [base], detail_links="article a[href]"))
        equal("only the list and its two pages", sorted(s.paths("shop")), ["/in", "/in/1", "/in/2"])
        equal("scope event", [e["count"] for e in b.records("event") if e["event"] == "scope"], [6])
        s.clear()
        r = b.run(web_job([base + "/away", base + "/up", base + "/near", base + "/hop5", base + "/hop6"], [base], job="moved"))
        why = {x["source"]["url"].split("/in")[1]: (x["outcome"], x["reason"]) for x in b.records("target")}
        equal("a redirect to another server", why["/away"], ("not_verifiable", "redirect_out_of_scope"))
        equal("a redirect out of the path", why["/up"], ("not_verifiable", "redirect_out_of_scope"))
        equal("a redirect inside is followed", why["/1"], ("ok", None))
        equal("five redirects are followed", why["/hop0"], ("ok", None))
        equal("the sixth is not", why["/hop1"], ("not_verifiable", "too_many_redirects"))
        equal("redirects are requests, not pages", (r.requests, r.pages), (s.count("shop"), 5))
        equal("the other server heard nothing", s.count("other"), 0)
        check("and /admin was never asked for", "/admin" not in s.paths("shop"))


@test("#10 two processes and one site")
def _(tmp):
    others_done = threading.Event()                     # the first one stays at work until then, however slow the machine is

    def shop(n, p):
        if n > 3:
            others_done.wait(25)
        return Reply(body=detail(p))
    with Sites(shop=shop, free=ok) as s:
        first = child(tmp, web_job(pages(s, "shop", 30), job="first"), "one")
        while s.count("shop") < 3:
            time.sleep(0.01)
        done = {name: finished(child(tmp, web_job([f"{s.url['shop']}/{name}/{i}" for i in range(3)] + pages(s, "free", 2), job="second"), name)) for name in ("two", "one")}
        others_done.set()
        for name, r in done.items():
            equal(f"second process, project {name}", (r["outcomes"], r["pending"], r["stop"]), ({"ok": 2}, 3, "groups_unavailable"))
            equal("why", [x["reason"] for x in r["sites"].values()], ["group_in_use"])
        equal("the first one finished", finished(first)["outcomes"], {"ok": 30})
        equal("the shared site heard only the first", {p for p in s.paths("shop") if p.count("/") > 1}, set())
        r = finished(child(tmp, web_job([f"{s.url['shop']}/two/{i}" for i in range(3)], job="second"), "two"))
        equal("afterwards it is free", r["outcomes"], {"ok": 3})


@test("#24 strikes add up over runs")
def _(tmp):
    with Sites(busy=lambda n, p: Reply(429, headers={"Retry-After": "3000"})) as s:
        clock = FakeClock()
        for number, dropped in ((1, False), (2, False), (3, True)):
            b = Bench(tmp, clock=clock, per_group=1)
            b.run(web_job(pages(s, "busy", 5)))
            g = b.group(s, "busy")
            equal(f"run {number}: requests, strikes, dropped", (s.count("busy"), g.strikes, g.dropped), (number, number, dropped))
            b.close()
            clock.now += 3001
        b = Bench(tmp, clock=clock)
        b.run(web_job(pages(s, "busy", 5)))
        equal("a drop rests two hours, longer than the site asked", s.count("busy"), 3)


@test("#24 late answers, two formats of Retry-After, a restart and a manual release")
def _(tmp):
    clock = FakeClock()

    def busy(n, path):
        if path == "/old":
            return Reply(body=detail("old"), delay=0.25)            # sent before the rest, answered after it began
        return Reply(429, headers={"Retry-After": "100"})
    with Sites(busy=busy) as s:
        b = Bench(tmp, clock=clock, max_wait=0.0)
        r = b.run(web_job([s.url["busy"] + "/old", s.url["busy"] + "/new", s.url["busy"] + "/next"]))
        g = b.group(s, "busy")
        equal("the older 200 is kept as a page", b.titles(), ["old"])
        equal("and does not end the rest", (g.strikes, round(g.until - clock.now), s.count("busy"), r.pending), (1, 100, 2, 1))

    group = LimitGroup("site:x.example", "x.example")
    b = Bench(tmp, "q", state="other", clock=clock)
    b.storage.ledger.open_run("r", "j", clock.now, {}, {})
    policy = Policy(state=b.state, ledger=b.storage.ledger, run="r", job="j", limits={"requests": 99, "pages": 99, "spend": None},
                    scope=Scope(["http://x.example/"]), tuning=Tuning(delay=0.0), clock=clock)
    from gunsmith_core.connector import Answer, resume_time
    first, second = (policy.check(group, "http://x.example/", target=None, policy=True) for _ in range(2))
    check("two are out", isinstance(first, Permit) and isinstance(second, Permit))
    date = resume_time(Answer("", 429, {"Retry-After": formatdate(clock.now + 500, usegmt=True)}), clock.now)
    policy.observe(first, Signal.RATE_LIMITED, resume_at=date)
    policy.observe(second, Signal.RATE_LIMITED, resume_at=resume_time(Answer("", 429, {"retry-after": "100"}), clock.now))
    g = b.state.group(group.id)
    equal("the later deadline holds, one strike", (round(g.until - clock.now), g.policy_strikes), (500, 1))
    policy.close()
    b.state.close()
    b = Bench(tmp, "q", state="other", clock=clock)
    equal("a restart keeps it", round(b.state.group(group.id).until - clock.now), 500)
    g.local_until = clock.now + 7200
    b.state.save(group, g)
    code, text = cli(tmp, "release", "x.example", state="other")
    equal("release from a pipe", (code, round(b.state.group(group.id).until - clock.now)), (2, 7200))
    code, text = cli(tmp, "release", "x.example", typed="yes\n", state="other")
    g = b.state.group(group.id)
    equal("release at a terminal ends our own rest only", (code, round(g.until - clock.now), g.policy_strikes, g.needs_probe), (0, 500, 1, True))
    equal("unreadable values fall back to the default", [resume_time(Answer("", 429, {"Retry-After": v}), 5.0) for v in ("", "soon", "-3")], [None] * 3)


main()
