"""Regression checks for accounting, erasure, admission and redaction."""

import json
import time
from urllib.parse import quote

from harness import check, equal, main, test
from bench import Bench, FakeClock, child, cli, dump, killed, last_run, on_disk, star, web_job
from fake_sites import Reply, Sites, detail, listing
from fixture_connectors import FixtureSearch, FixtureWeb
from gunsmith_core.connector import Answer
from gunsmith_core.deletion import forget
from gunsmith_core.job import Grant
from gunsmith_core.keys import LimitGroup, Scope, digest, normalize_url
from gunsmith_core.optout import OptOut
from gunsmith_core.outcomes import Signal
from gunsmith_core.policy import Policy, Tuning

ok = lambda n, path: Reply(body=detail("T " + path))
JSON = {"Content-Type": "application/json"}
FOUND = json.dumps({"organic": [{"link": "https://m.example/a", "title": "a"}, {"link": "https://m.example/b", "title": "b"}]})


def search_job(seeds, spend=5, **more) -> dict:
    seeds = [seeds] if isinstance(seeds, str) else seeds
    return {"version": 1, "project": "demo", "job": "search", "capability": "web_search", "seeds": seeds, "scope": seeds, "revisit": "every_run",
            "limits": {"spend": spend}, "expected": {"fields": ["link", "title", "position"], "count": 2, "empty_ok": False},
            "options": {"query": "q", "country": "gb", "language": "en", "page": 1, "pagination": "none"}} | more


def bills(bench):
    return [tuple(r) for r in bench.storage.ledger._all("SELECT amount/1000000, state FROM reservations ORDER BY id")]


# ---------------------------------------------------------------- D01

@test("D01 #14 #23 a paid 503: rate evidence kept, money uncertain, no second send")
def _(tmp):
    def api(n, p):
        return Reply(503, headers={"Retry-After": "1"}) if n == 1 else Reply(body=FOUND, headers=JSON)
    with Sites(api=api) as s:
        url, clock = s.url["api"] + "/search", FakeClock()
        b = Bench(tmp, clock=clock, per_group=1)
        job, grant = search_job(url), Grant((url,), spend=5, cost_per_request=1)
        r = b.run(job, FixtureSearch(), grant)
        equal("arrivals, stop, spent", (s.count("api"), r.stop, r.spent), (1, "billing_uncertain", 1.0))
        equal("the reservation", bills(b), [(1, "uncertain")])
        t = b.records("target")[-1]
        equal("the target keeps the rate evidence", (t["outcome"], t["reason"], t["evidence"]["status"]), ("blocked", "rate_limited", 503))
        group = FixtureSearch().limit_group(None)
        equal("the deadline is kept", round(b.state.group(group.id).provider_until - clock.now), 1)
        clock.now += 10
        equal("resumed after the rest", (b.run(job, FixtureSearch(), grant, resume=r.run).stop, s.count("api")), ("billing_uncertain", 1))
        equal("a fresh run", (b.run(job, FixtureSearch(), grant).stop, s.count("api")), ("billing_uncertain", 1))
    with Sites(shop=lambda n, p: Reply(503, headers={"Retry-After": "1"}) if n == 1 else ok(n, p)) as s:
        r = Bench(tmp, "free", "frees", clock=FakeClock()).run(web_job(s.url["shop"] + "/a"))
        equal("a free 503 still recovers", (r.outcomes, s.count("shop")), ({"ok": 1}, 2))


# ---------------------------------------------------------------- D02

@test("D02 #14 a cost confirmation that expires during the run")
def _(tmp):
    with Sites(api=lambda n, p: Reply(body=FOUND, headers=JSON)) as s:
        urls = [s.url["api"] + "/search/1", s.url["api"] + "/search/2"]
        code, _text = cli(tmp, "confirm", "cost", "--project", "demo", "--job", "search", "--credential", "fixture-search", "main", "--ceiling", "2", "--hours", "0.001", typed="yes\n")
        equal("confirmed for 3.6 seconds", code, 0)
        b = Bench(tmp, clock=FakeClock(time.time()), delay=10.0, per_group=1)
        r = b.run(search_job(urls), FixtureSearch(), Grant(tuple(urls), cost_per_request=1))
        equal("ten seconds later the second request is not sent", (s.count("api"), r.spent, r.pending, r.stop), (1, 1.0, 1, "needs_confirmation"))
        equal("why it waits", b.records("target")[-1]["reason"], "needs_confirmation")
        s.clear()
        r = Bench(tmp, "q", clock=FakeClock(time.time()), delay=10.0).run(search_job(urls), FixtureSearch(), Grant(tuple(urls), spend=2, cost_per_request=1))
        equal("the caller's own grant does not expire", (s.count("api"), r.outcomes), (2, {"ok": 2}))


# ---------------------------------------------------------------- D03

@test("D03 #3 #9 #24 a redirect to a resting site waits for that site")
def _(tmp):
    with Sites() as s:
        s.add("b", lambda n, p: Reply(429, headers={"Retry-After": "7200"}) if p == "/first" else ok(n, p))
        s.add("a", lambda n, p: Reply(302, headers={"Location": s.url["b"] + "/new"}) if p == "/moved" else ok(n, p))
        clock = FakeClock()
        b = Bench(tmp, clock=clock, per_group=1)
        b.run(web_job(s.url["b"] + "/first", job="earlier"))
        s.clear()
        both = [s.url["a"] + "/", s.url["b"] + "/"]
        job = web_job([s.url["a"] + "/moved", s.url["a"] + "/plain"], both)
        r = b.run(job)
        equal("arrivals at the resting site", s.count("b"), 0)
        equal("the other page is done, the moved one waits", (r.outcomes, r.pending, b.records("target")[-1]["reason"]), ({"ok": 1}, 1, "resting"))
        a_before = b.group(s, "a")
        clock.now += 7201
        r = b.run(job, resume=r.run)
        equal("after the rest it is fetched there", (s.count("b"), r.outcomes, r.pages), (1, {"ok": 2}, 2))
        equal("the answer counted for that site: its strike is gone", b.group(s, "b").strikes, 0)
        equal("and not for the first site", b.group(s, "a"), a_before)
    with Sites() as s:
        s.add("b", lambda n, p: Reply(429, headers={"Retry-After": "3000"}))
        s.add("a", lambda n, p: Reply(302, headers={"Location": s.url["b"] + "/new"}))
        b = Bench(tmp, "q", "qs", clock=FakeClock())
        b.run(web_job(s.url["a"] + "/moved", [s.url["a"] + "/", s.url["b"] + "/"]))
        equal("a refusal by the destination is its own strike", (b.group(s, "a").strikes, b.group(s, "b").strikes), (0, 1))


@test("D03 #13 a robots lookup that moves to a resting site")
def _(tmp):
    with Sites() as s:
        s.add("b", lambda n, p: Reply(429, headers={"Retry-After": "7200"}) if p == "/first" else Reply(404))
        s.add("a", lambda n, p: Reply(302, headers={"Location": s.url["b"] + "/robots.txt"}) if p == "/robots.txt" else ok(n, p))
        clock = FakeClock()
        b = Bench(tmp, clock=clock, per_group=1)
        b.run(web_job(s.url["b"] + "/first", job="earlier"))
        s.clear()
        job = web_job([s.url["a"] + "/1", s.url["a"] + "/2"], [s.url["a"] + "/", s.url["b"] + "/"])
        r = b.run(job, robots_txt_obey=True, robots_parser=star)
        equal("nothing at the resting site, no page without its lookup", (s.count("b"), s.paths("a"), r.pending), (0, ["/robots.txt"], 2))
        equal("why", {t["reason"] for t in b.records("target")}, {"robots_unsettled"})
        clock.now += 7201
        equal("later", (b.run(job, robots_txt_obey=True, robots_parser=star).outcomes, s.count("b")), ({"ok": 2}, 1))


# ---------------------------------------------------------------- D04

@test("D04 #9 #13 unfinished work outside today's scope sends nothing, not even a lookup")
def _(tmp):
    robots = lambda n, p: Reply(404) if p == "/robots.txt" else ok(n, p)
    for number, status in enumerate((500, 404)):
        with Sites(old=lambda n, p: Reply(500 if p != "/robots.txt" else status), new=robots) as s:
            b = Bench(tmp, f"p{number}", f"s{number}")
            b.run(web_job(s.url["old"] + "/page", limits={"requests": 1}))
            s.clear()
            r = b.run(web_job(s.url["new"] + "/page"), robots_txt_obey=True, robots_parser=star)
            equal(f"lookup {status}: arrivals at the old and the new site", (s.count("old"), s.paths("new")), (0, ["/robots.txt", "/page"]))
            equal("the old page is kept and explained", (r.outcomes, r.pending, b.records("target")[-1]["reason"]), ({"ok": 1}, 1, "out_of_scope"))
            s.clear()
            b.run(web_job([s.url["new"] + "/page", s.url["old"] + "/page"]))
            equal("a later job with the right scope tries it again", s.count("old") > 0, True)


# ---------------------------------------------------------------- D05

@test("D05 #5 #21 a resumed run keeps the retry count and the wait")
def _(tmp):
    with Sites(ill=lambda n, p: Reply(500)) as s:
        clock = FakeClock()
        b = Bench(tmp, clock=clock, max_wait=0.03)
        job = web_job(s.url["ill"] + "/a")
        r = b.run(job)
        equal("first part", (s.count("ill"), r.stop, [round(x, 3) for x in clock.slept]), (2, "wait_limit", [0.02]))
        for _ in range(2):
            r2 = b.run(job, resume=r.run)
        equal("resumed twice with the wait still running", (s.count("ill"), r2.stop, r2.pending), (2, "wait_limit", 1))
        clock.now += 0.05
        r3 = b.run(job, resume=r.run)
        equal("after the wait: the third and last request", (s.count("ill"), r3.outcomes), (3, {"failed": 1}))
        clock.now += 60
        b.run(job, resume=r.run)
        equal("no fourth", s.count("ill"), 3)
        b.run(job)
        equal("a new run starts a new sequence", s.count("ill"), 5)


@test("D05 #5 #7 a run that is killed during its third try does not get a fourth")
def _(tmp):
    with Sites(ill=lambda n, p: Reply(500)) as s:
        job = web_job(s.url["ill"] + "/a")
        check("killed", killed(child(tmp, job, kill="sent:3")))
        b = Bench(tmp)
        r = b.run(job, resume=last_run(tmp))
        t = b.records("target")[-1]
        equal("arrivals, and what is recorded", (s.count("ill"), r.outcomes, t["reason"], t["evidence"]["sends"]), (3, {"failed": 1}, "server_error", 3))


@test("D05 #13 so does the count of a robots lookup")
def _(tmp):
    with Sites(ill=lambda n, p: Reply(500) if p == "/robots.txt" else ok(n, p)) as s:
        clock = FakeClock()
        b = Bench(tmp, clock=clock, max_wait=0.03)
        job = web_job([s.url["ill"] + "/a", s.url["ill"] + "/b"])
        r = b.run(job, robots_txt_obey=True, robots_parser=star)
        b.run(job, resume=r.run, robots_parser=star)
        equal("while the wait runs", s.paths("ill"), ["/robots.txt"] * 2)
        clock.now += 0.05
        r = b.run(job, resume=r.run, robots_parser=star)
        equal("after it", (s.paths("ill"), r.outcomes), (["/robots.txt"] * 3, {"not_verifiable": 2}))


# ---------------------------------------------------------------- D06

@test("D06 #15 #25 forget a page that was redirected, by its first, a middle and its last address")
def _(tmp):
    def shop(n, p):
        return Reply(302, headers={"Location": {"/old": "/mid", "/mid": "/new"}[p]}) if p in ("/old", "/mid") else ok(n, p)
    for number, path in enumerate(("/old", "/mid", "/new")):
        with Sites(shop=shop) as s:
            b = Bench(tmp, f"p{number}", f"s{number}")
            job = web_job([s.url["shop"] + "/old", s.url["shop"] + "/other"])
            b.run(job)
            old = normalize_url(s.url["shop"] + "/old")
            keys = {digest(kind, "demo", "job", old) for kind in ("target", "item")}
            before = on_disk(tmp / f"p{number}" / "output")
            check(f"{path}: both keys were in the output", all(k in before for k in keys))
            spent = b.storage.ledger._one("SELECT requests FROM runs")[0]
            forget(s.url["shop"] + path, b.storage, b.state)
            after = on_disk(tmp / f"p{number}" / "output", tmp / f"p{number}" / "none") + (tmp / f"p{number}" / "targets.jsonl").read_text()
            equal("keys and addresses left in the output and the references", [x for x in (*keys, "/old", "/mid", "/new") if x in after], [])
            tables = {t: [tuple(r) for r in b.storage.ledger._all(f"SELECT * FROM {t}")] for t in ("targets", "visits", "items", "sources", "children")}
            equal("keys left in the ledger", [k for k in keys if k in dump(tables)], [])
            equal("the other page and the counters stay", (b.titles(), b.storage.ledger._one("SELECT requests FROM runs")[0]), (["T /other"], spent))
            s.clear()
            r = b.run(job, optout=OptOut([s.url["shop"] + path]))
            equal("with the opt-out active it does not come back", (b.titles(), "/new" in s.paths("shop"), r.outcomes.get("opted_out")), (["T /other"], False, 1))


@test("D06 #15 forget one address with a query, and leave its neighbours")
def _(tmp):
    with Sites(shop=ok) as s:
        b = Bench(tmp)
        b.run(web_job([s.url["shop"] + x for x in ("/view?id=1", "/view?id=2", "/view?utm_source=x&id=3")]))
        counts = forget(s.url["shop"] + "/view?id=1", b.storage, b.state)
        equal("gone", (counts["targets"], counts["items"]), (1, 1))
        equal("the others stay", b.titles(), ["T /view?id=2", "T /view?utm_source=x&id=3"])
        s.clear()
        r = b.run(web_job([s.url["shop"] + x for x in ("/view?id=1", "/view?id=4")]), optout=OptOut([s.url["shop"] + "/view?id=1"]))
        equal("the opt-out list reads it the same way", (s.paths("shop"), r.outcomes), (["/view?id=4"], {"ok": 1, "opted_out": 1}))
        equal("an address without a query takes everything there", forget(s.url["shop"] + "/view", b.storage, b.state)["targets"], 3)


# ---------------------------------------------------------------- D07

@test("D07 #16 a secret in the job itself")
def _(tmp):
    secret = "LocalTest/Marker+77"
    forms = (secret, quote(secret, safe=""), quote(secret, safe="").lower())
    with Sites(shop=ok) as s:
        c = lambda: FixtureWeb({"site": secret})
        base = web_job(s.url["shop"] + "/a")
        cases = {"an unsupported paging value": base | {"options": {"pagination": secret}}, "an option name": base | {"options": {"pagination": "none", secret: 1}},
                 "a field name": base | {"expected": {"fields": ["title", secret], "count": None, "empty_ok": False}},
                 "the job name": base | {"job": f"nightly {secret}"}, "the project name": base | {"project": quote(secret, safe="")},
                 "an unknown field": base | {secret: 1}, "the capability": base | {"capability": secret}, "a spending limit": base | {"limits": {"spend": secret}},
                 "a scope entry": base | {"scope": [s.url["shop"] + "/a?x=" + secret]}}
        for number, (name, job) in enumerate(cases.items()):
            b = Bench(tmp, f"p{number}", f"s{number}")
            try:
                r = b.run(job, c(), grant=Grant((s.url["shop"] + "/",)))
                said, stop = dump(r.__dict__), r.stop
            except Exception as exc:                # noqa: BLE001 - its text is what is being checked
                said, stop = f"{type(exc).__name__}: {exc}", "raised"
            seen = said + on_disk(tmp / f"p{number}", tmp / f"s{number}") + " ".join(str(p) for p in tmp.rglob("*"))
            equal(f"{name}: refused, nothing sent, nothing shown", (stop != "raised" and r.run is None, len(s.hits), [f for f in forms if f in seen]), (True, 0, []))

        class Broken(FixtureWeb):
            def limit_group(self, target):
                raise RuntimeError(f"no group for {secret}")
        try:
            r = Bench(tmp, "b").run(base, Broken({"site": secret}))
            said = dump(r.__dict__)
        except Exception as exc:                    # noqa: BLE001
            said = f"{exc} {exc.__cause__} {exc.__context__ if not exc.__suppress_context__ else ''}"
        check("a connector that fails before the first send", not any(f in said for f in forms), said)
    r = Bench(tmp, "c").run(web_job("http://127.0.0.1:9/a", limits={"spend": "many"}))
    equal("a value that is no number is an invalid job, not an exception", (r.stop, r.pending, r.requests), ("invalid_job", 1, 0))


# ---------------------------------------------------------------- D08

@test("D08 #25 an empty list when some entries were expected")
def _(tmp):
    with Sites(shop=lambda n, p: Reply(body=listing([]))) as s:
        for number, (count, outcome, again) in enumerate(((2, ("not_verifiable", "count_mismatch"), 1), (None, ("ok", "verified_empty"), 0), (0, ("ok", "verified_empty"), 0))):
            b = Bench(tmp, f"p{number}", f"s{number}")
            job = web_job(s.url["shop"] + "/list", rows=True, expected={"count": count, "empty_ok": True})
            b.run(job)
            t = b.records("target")[-1]
            equal(f"expected {count}, found 0", (t["outcome"], t["reason"]), outcome)
            equal("requests of the next run", b.run(job).requests, again)

    def two(n, p):
        row = '<li data-id="same" data-title="t"></li>'
        return Reply(body=listing([], row + ('<a rel="next" href="/list?p=2">n</a>' if p == "/list" else "")))
    with Sites(shop=two) as s:
        b = Bench(tmp, "paged", "pageds")
        r = b.run(web_job(s.url["shop"] + "/list", rows=True, expected={"count": 2}) | {"options": {"rows": True, "pagination": "next_link"}})
        f = b.records("footer")[0]
        equal("over several pages no count is claimed", (r.outcomes, f["job_items"], f["count"]), ({"ok": 2}, 1, {"expected": 2, "compared": False}))


# ---------------------------------------------------------------- D09

@test("D09 #17 #18 #24 two answers in flight, one passive and one interactive, in both orders")
def _(tmp):
    for number, order in enumerate((("passive", "interactive"), ("interactive", "passive"))):
        group = LimitGroup("site:x.example", "x.example")
        b = Bench(tmp, f"p{number}", f"s{number}", clock=FakeClock())
        b.storage.ledger.open_run("r", "j", b.clock.now, {}, {})
        policy = Policy(state=b.state, ledger=b.storage.ledger, run="r", job="j", limits={"requests": 99, "pages": 99, "spend": None},
                        scope=Scope(["http://x.example/"]), tuning=Tuning(delay=0.0, per_group=3), clock=b.clock)
        permits = [policy.check(group, "http://x.example/", target=None) for _ in range(3)]
        policy.observe(permits[0], Signal.BOT_CHECK, kind=order[0], resume_at=b.clock.now + 100)
        policy.observe(permits[1], Signal.BOT_CHECK, kind=order[1], resume_at=b.clock.now + 900)
        policy.observe(permits[2], Signal.OK)
        equal(f"{order[0]} first: one open question", [(c.kind, c.state) for c in b.state.checks()], [("interactive", "open")])
        equal("one occurrence", b.state._db.execute("SELECT COUNT(*) FROM checks").fetchone()[0], 1)
        equal("the later deadline", round(b.state.group(group.id).provider_until - b.clock.now), 900)
        policy.close()
    # The same through whole runs: the slow answer is interactive or passive.
    screens = {"passive": "<title>Just a moment...</title><p>Checking your browser</p>", "interactive": '<title>x</title><div class="g-recaptcha"></div>'}
    for number, order in enumerate((("passive", "interactive"), ("interactive", "passive"))):
        with Sites(gate=lambda n, p: Reply(200, screens[order[0]]) if p == "/fast" else Reply(200, screens[order[1]], delay=0.2)) as s:
            b = Bench(tmp, f"r{number}", f"t{number}")
            b.run(web_job([s.url["gate"] + x for x in ("/fast", "/slow", "/next")]))
            equal(f"run, {order[0]} first", ([(c.kind, c.state, c.waiting) for c in b.state.checks()], s.count("gate")), ([("interactive", "open", 3)], 2))
            equal("each target keeps what it saw", sorted(t["reason"] for t in b.records("target") if t["outcome"]), ["bot_check_interactive", "bot_check_passive"])


# ---------------------------------------------------------------- D10

@test("D10 #25 an answer without a content type")
def _(tmp):
    class Typed(FixtureWeb):
        kind = None

        def fetch(self, target, url, timeout):
            return Answer(url, self.status, {} if self.kind is None else {"content-type": self.kind}, detail("Title").encode())
    for number, (kind, status, expected) in enumerate(((None, 200, ("not_verifiable", "missing_content_type", 0)), ("application/pdf", 200, ("not_verifiable", "unexpected_content_type", 0)),
                                                       ("text/html; charset=utf-8", 200, ("ok", None, 1)), (None, 403, ("blocked", "refused", 0)), (None, 404, ("absent", "not_found", 0)))):
        c = Typed()
        c.kind, c.status = kind, status
        b = Bench(tmp, f"p{number}", f"s{number}")
        b.run(web_job("http://127.0.0.1:9/a"), c)
        t = b.records("target")[-1]
        equal(f"{kind}, {status}", (t["outcome"], t["reason"], len(b.records("item"))), expected)

    class Knows(Typed):
        def content_type(self, answer):
            return super().content_type(answer) or "text/html"      # the connector vouches for it
    c = Knows()
    c.status = 200
    b = Bench(tmp, "k", "ks")
    b.run(web_job("http://127.0.0.1:9/a"), c)
    equal("a connector may supply the type", b.records("target")[-1]["outcome"], "ok")


main()
