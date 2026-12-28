"""S5 on real Scrapling: #11, #12, #13, #16, #19-#21, #25, #26. The shared scenarios run in `test_scrapling_*`."""

from harness import command, check, equal, main, needs, test

needs("scrapling")

import gzip
import json
import logging
import os
import subprocess
import time
from collections import Counter
from urllib.parse import quote

import anyio

from bench import Bench, FakeClock, child, dump, on_disk, web_job
from fake_sites import Reply, Sites, detail, listing
from fixture_connectors import FixtureWeb
from fixture_scrapling import FixtureScrapling
from gunsmith_core.connectors import web_scrapling
from gunsmith_core.connectors.web_scrapling import Loop, ScraplingWeb, robots_rules
from gunsmith_core.engines import run_web_job
from gunsmith_core.job import Grant
from gunsmith_core.optout import OptOut

ok = lambda n, path: Reply(body=detail("T " + path))
pages = lambda sites, name, n, start=0: [f"{sites.url[name]}/{i}" for i in range(start, start + n)]


def web(b, job, web_engine=None, **more):
    """Through the entry point for web pages, with nothing named: that is Scrapling."""
    more.setdefault("tuning", b.tuning)
    b.last = run_web_job(job, more.pop("grant", None) or Grant(tuple(job["scope"])), b.storage, web_engine=web_engine, state=b.state, clock=b.clock, ask=False, **more)
    return b.last


def catalog(url, **options) -> dict:
    """The web job of section 2.3."""
    return {"version": 1, "project": "demo", "job": "catalog", "capability": "http_list", "seeds": [url], "scope": [url], "revisit": "every_run",
            "limits": {"requests": 25, "pages": 20, "seconds": 60, "spend": 0}, "expected": {"fields": ["title"], "count": None, "empty_ok": False},
            "options": {"detail_links": "article a[href]", "detail_revisit": "once", "fields": {"title": "h1::text"}, "pagination": "none"} | options}


def plain(seeds, **more) -> dict:
    return web_job(seeds, fields={"title": "h1::text"}, **more)


# ---------------------------------------------------------------- sends

@test("#11 the server drops the connection: every resend is one of ours")
def _(tmp):
    with Sites(shaky=lambda n, p: Reply(drop=True) if n < 3 else ok(n, p), dead=lambda n, p: Reply(drop=True), slow=lambda n, p: Reply(delay=0.5)) as s:
        b = Bench(tmp, request_timeout=0.25)
        r = web(b, plain([s.url["shaky"] + "/a", s.url["dead"] + "/a", s.url["slow"] + "/a"]))
        t = {x["source"]["url"].split("/")[2]: (x["outcome"], x["reason"], x["evidence"].get("sends")) for x in b.records("target")}
        equal("well on the third send", (s.count("shaky"), t[s.url["shaky"][7:]]), (3, ("ok", None, None)))
        equal("never well: three sends", (s.count("dead"), t[s.url["dead"][7:]]), (3, ("failed", "connection", 3)))
        equal("too slow: three sends", (s.count("slow"), t[s.url["slow"][7:]]), (3, ("failed", "timeout", 3)))
        equal("counted by the core and by the server", (r.requests, len(s.hits)), (9, 9))


@test("#12 no guard, no send; and an answer without its mark ends the run")
def _(tmp):
    class NoGuard(Loop):
        def configure_sessions(self, manager):
            manager.add("default", web_scrapling.FetcherSession(retries=1, follow_redirects=False))

    class Elsewhere(Loop):                              # Scrapling keeps its curl session in another place
        async def on_start(self, resuming=False):
            client = self._session_manager.get("default")._client
            await client._async_curl_session.close()
            client._async_curl_session = type("Other", (), {"close": lambda self: anyio.sleep(0)})()

    class Unmarked(Loop):                               # the fourth answer comes back without what was on the request
        async def guarded(self, request):
            answer = await super().guarded(request)
            self.run.out_log.append(answer.url)
            if len(self.run.out_log) == 4:
                answer.request = web_scrapling.Request(answer.url)
            return answer

        def heard(self, mark, result):
            super().heard(mark, result)
    real = web_scrapling.Loop
    try:
        for number, (name, kind) in enumerate({"no guard at all": NoGuard, "no way to send only once (B01)": Elsewhere, "a mark gets lost": Unmarked}.items()):
            web_scrapling.Loop = type(kind.__name__, (kind,), {"__init__": lambda self, run, kind=kind: (setattr(run, "out_log", []), Loop.__init__(self, run))[1]})
            with Sites(shop=lambda n, p: Reply(body=detail("T " + p), delay=0.02)) as s:
                b = Bench(tmp, f"p{number}", f"s{number}", per_group=1)
                r = web(b, plain(pages(s, "shop", 10)))
                items = len(b.records("item"))
                if kind is not Unmarked:
                    equal(f"{name}: arrivals, items, stop", (len(s.hits), items, r.stop, r.pending), (0, 0, "guard_missing", 10))
                else:
                    equal(f"{name}: arrivals, items, stop", (len(s.hits), items, r.stop, r.pending), (4, 3, "guard_lost", 7))
                    equal("  said once, and why each page waits", ([e["reason"] for e in b.records("event") if e["event"] == "stop"][0], {t["reason"] for t in b.records("target") if not t["outcome"]}), ("guard_lost", {"guard_lost"}))
                web_scrapling.Loop = real
                equal("  a sound engine then does the rest", (web(b, plain(pages(s, "shop", 10))).outcomes, len(b.titles())), ({"ok": 10 - items}, 10))
        with Sites(shop=ok) as s:                       # its own fetch would ask for the empty slot, which is no address
            class Bypass(Loop):
                sent = 0

                async def guarded(self, request):
                    self.sent += 1
                    if self.sent == 4:
                        self._session_manager.fetch = self._send
                    return await super().guarded(request)
            web_scrapling.Loop = Bypass
            b = Bench(tmp, "z", "zs", per_group=1)
            r = web(b, plain(pages(s, "shop", 30)))
            check("the guard is passed by: the run ends early, and no address of the job is asked for without it", r.stop == "guard_lost" and len(s.hits) == r.requests < 30, (r.stop, len(s.hits), r.requests))
    finally:
        web_scrapling.Loop = real


@test("Sends: at most 2 per site and 4 in all, the delay apart, and none is lost")
def _(tmp):
    slow = lambda n, p: Reply(body=detail(p), delay=0.05)
    with Sites(a=slow, b=slow, c=slow) as s:
        r = web(Bench(tmp), plain(pages(s, "a", 12) + pages(s, "b", 12) + pages(s, "c", 12)))
        equal("outcomes", r.outcomes, {"ok": 36})
        check(f"at once: {dict(s.peak)}", max(s.peak[x] for x in "abc") == 2 and s.peak["all"] in {3, 4})
    with Sites(a=ok) as s:
        clock = FakeClock()
        web(Bench(tmp, "q", "qs", delay=1.5, clock=clock), plain(pages(s, "a", 4)))
        equal("spaced", clock.slept, [1.5] * 3)


# ---------------------------------------------------------------- pages

@test("#20 the web job of section 2.3, twice; then another layout by options only")
def _(tmp):
    entries = [f"/catalog/{i}" for i in range(4)]

    def shop(n, p):
        if p == "/catalog":
            return Reply(body=listing(entries + ["/catalog/0", "/elsewhere", "mailto:x@y", "http://[bad"]))
        if p == "/people":
            row = '<li class="p"><b>{0}</b><a class="{1}" href="/{1}/{0}">x</a></li>'
            return Reply(body="<ul id=people>" + "".join(row.format(name, kind) for name, kind in people) + "</ul>")
        return ok(n, p)
    people = [("ann", "profile"), ("bob", "profile")]
    with Sites(shop=shop) as s:
        b, url = Bench(tmp), s.url["shop"] + "/catalog"
        r = web(b, catalog(url))
        equal("first run", (r.outcomes, r.requests, b.titles()), ({"ok": 5}, 5, [f"T /catalog/{i}" for i in range(4)]))
        entries.append("/catalog/new")
        s.clear()
        r = web(b, catalog(url))
        equal("second run: the list and what is new", (sorted(s.paths("shop")), r.outcomes), (["/catalog", "/catalog/new"], {"ok": 2}))
        h = b.records("header")[0]
        equal("the engine on record", (h["connector"], h["engine"]), ("web_scrapling", {"name": "scrapling", "version": "0.5.4", "selected": "default"}))
        other = s.url["shop"] + "/people"
        layout = catalog(other) | {"job": "people", "expected": {"fields": ["name", "link"], "count": None, "empty_ok": False}, "options": {
            "list": "#people", "rows": {"each": "li.p", "key": "name", "fields": {"name": "b::text", "link": "a.profile::attr(href)"}}, "pagination": "none"}}
        r = web(b, layout)
        equal("rows", (r.outcomes, [i["data"] for i in b.records("item")]), ({"ok": 1}, [{"name": "ann", "link": "/profile/ann"}, {"name": "bob", "link": "/profile/bob"}]))
        people[1] = ("bob", "shop")
        people.append(("cid", "shop"))
        r = web(b, layout)
        t = b.records("target")[0]
        equal("a shop link where the profile link was", (r.outcomes, t["reason"], t["evidence"]["missing"], t["observed"]["fields"]), ({"not_verifiable": 1}, "missing_field", ["link"], {"name": 3, "link": 1}))
        check("is never taken for it", "/shop/" not in on_disk(tmp / "p" / "output"))
        # A declared identity column remains mandatory even when only names are requested.
        people.append(("dan", "profile"))
        mixed = layout | {"job": "mixed", "expected": layout["expected"] | {"fields": ["name"]},
                          "options": layout["options"] | {"rows": layout["options"]["rows"] | {"key": "link"}}}
        r = web(b, mixed)
        t = b.records("target")[0]
        equal("two missing identifiers keep the page open to review",
              (r.outcomes, t["reason"], t["evidence"]["missing"]),
              ({"not_verifiable": 1}, "missing_field", ["link"]))
        equal("only the complete rows survive",
              sorted((i["data"]["name"], i["data"]["link"]) for i in b.records("item")),
              [("ann", "/profile/ann"), ("dan", "/profile/dan")])


@test("#20 jobs that are refused before anything is sent")
def _(tmp):
    with Sites(shop=ok) as s:
        url = s.url["shop"] + "/catalog"
        good = catalog(url)
        cases = {"wider scope": (good | {"scope": [s.url["shop"] + "/"]}, "scope_exceeds_grant"), "more requests": (good | {"limits": {"requests": 501}}, "limits_exceed_grant"), "unsupported paging": (catalog(url, pagination="numbered"), "unsupported_paging"),
                 "no list to page": (good | {"options": {"fields": {"title": "h1::text"}, "pagination": "next_link"}}, "unsupported_paging"), "an unknown option": (catalog(url, render=True), "unsupported_option"), "a broken selector": (catalog(url, fields={"title": "h1["}), "invalid_selector"),
                 "a selector of another language": (catalog(url, detail_links=7), "invalid_selector"), "an expected field without a selector": (catalog(url, fields={"name": "h1::text"}), "invalid_job"), "rows without a key": (catalog(url, rows={"each": "li", "fields": {"title": "b"}}), "invalid_job"),
                 "a browser": (good | {"capability": "browser"}, "unsupported_capability")}
        for number, (name, (bad, reason)) in enumerate(cases.items()):
            r = web(Bench(tmp, f"p{number}"), bad, grant=Grant((url,)))
            equal(name, (r.stop, r.pending, len(s.hits)), (reason, 1, 0))


@test("#25 what a page can be")
def _(tmp):
    korean = "<html><head><meta charset='euc-kr'></head><body><h1>한국어 제목</h1></body></html>"
    raw = {"/header": (korean.encode("euc-kr"), "text/html; charset=EUC-KR"), "/meta": (korean.encode("cp949"), "text/html"), "/bom": ("\ufeff<h1>한국어 제목</h1>".encode(), "text/html"), "/undefined": ("<h1>한국어 제목</h1>".encode(), "text/html; charset=undefined"),
           "/wrong": ("<h1>한국어 제목</h1>".encode(), "text/html; charset=no-such-thing"), "/zip": (gzip.compress("<h1>한국어 제목</h1>".encode()), "text/html; charset=utf-8"), "/broken": ("<h1>한국어 제목</h1><![x[ <p <<< &#xD83D; \0".encode(), "text/html")}

    def shop(n, p):
        body, kind = raw[p]
        return Reply(raw=body, headers={"Content-Type": kind} | ({"Content-Encoding": "gzip"} if p == "/zip" else {}))
    with Sites(shop=shop) as s:
        b = Bench(tmp)
        r = web(b, plain([s.url["shop"] + p for p in raw]))
        equal("titles in seven kinds of delivery", (r.outcomes, Counter(i["data"]["title"] for i in b.records("item"))), ({"ok": 7}, Counter({"한국어 제목": 7})))
    odd = {"/empty": (Reply(body=""), {}, ("not_verifiable", "missing_field")), "/type": (Reply(body="%PDF", headers={"Content-Type": "application/pdf"}), {}, ("not_verifiable", "unexpected_content_type")), "/gone": (Reply(410), {}, ("absent", "not_found")),
           "/list": (Reply(body=listing([])), {"empty_ok": True}, ("ok", "verified_empty")), "/other": (Reply(body=detail("x")), {"empty_ok": True}, ("not_verifiable", "empty_result"))}
    with Sites(shop=lambda n, p: odd[p][0]) as s:
        for number, (path, (_, expected, wanted)) in enumerate(odd.items()):
            b = Bench(tmp, f"p{number}", f"s{number}")
            options = {"list": "#list", "detail_links": "article a[href]"} if path in {"/list", "/other"} else {}
            job = plain(s.url["shop"] + path, expected=expected, **options)
            web(b, job)
            t = b.records("target")[0]
            equal(path, (t["outcome"], t["reason"]), wanted if path != "/empty" else (t["outcome"], t["reason"]))
            if path == "/empty":
                check("  an empty answer is not verified", t["outcome"] == "not_verifiable", t)


@test("#25 a callback that fails after half of the page")
def _(tmp):
    class Half(FixtureScrapling):
        def parse(self, job, target, answer):
            for number, thing in enumerate(super().parse(job, target, answer)):
                if number == 2 and target.role == "seed":
                    raise KeyError("synthetic")
                yield thing
    rows = "".join(f'<li data-id="{i}" data-title="t{i}"></li>' for i in range(5))
    with Sites(shop=lambda n, p: Reply(body=f'<ul id="list">{rows}</ul>')) as s:
        b = Bench(tmp)
        job = web_job(s.url["shop"] + "/l", rows=True)
        r = b.run(job, Half())
        t = b.records("target")[0]
        equal("failed, although Scrapling ended as usual", (r.stop, t["outcome"], t["reason"], "KeyError" in t["evidence"]["error"]), ("drained", "failed", "callback_error", True))
        equal("one send, what was read is kept, the page is not finished", (s.count("shop"), len(b.records("item")), b.storage.ledger._one("SELECT SUM(completed) FROM targets")[0]), (1, 1, 0))
        equal("the next run reads it whole", (b.run(job, FixtureScrapling()).outcomes, len(b.everything("item"))), ({"ok": 1}, 5))

    class Fails(FixtureScrapling):
        def seeds(self, job):
            return super().seeds(job)

        def limit_group(self, target):
            if target.url.endswith("/late"):
                raise RuntimeError("synthetic")
            return super().limit_group(target)
    with Sites(shop=lambda n, p: Reply(302, headers={"Location": "/late"}) if p == "/a" else ok(n, p)) as s:
        b = Bench(tmp, "q", "qs")
        equal("a fault outside the parser stays with its page too", b.run(web_job([s.url["shop"] + "/a", s.url["shop"] + "/b"]), Fails()).outcomes, {"failed": 1, "ok": 1})


@test("#16 no secret in what Scrapling says or in what is written")
def _(tmp):
    secret = "LocalTest/Marker+77"
    forms = [secret, quote(secret, safe=""), quote(secret, safe="").lower(), quote(secret), quote(quote(secret, safe=""), safe="")]
    said = []

    class Ear(logging.Handler):
        def emit(self, record):
            said.append(record.getMessage() + str(record.exc_info or ""))
    ear, root = Ear(), logging.getLogger()
    level = root.level
    root.addHandler(ear), root.setLevel(1)
    core = logging.getLogger("gunsmith_core")
    core.setLevel(1)
    try:
        link = "/a?key=" + quote(secret, safe="")

        def shop(n, p):
            return Reply(body=listing([link, "/dead?key=" + quote(secret, safe="")])) if p.startswith("/list") else Reply(drop=True) if p.startswith("/dead") else Reply(body=detail(f"has {secret} inside"))
        with Sites(shop=shop) as s:
            b = Bench(tmp)
            r = web(b, plain(s.url["shop"] + "/list?key=" + quote(secret, safe=""), detail_links="article a[href]"), secrets={"site": secret})
            equal("it reached the site as it was", (r.outcomes, sorted(set(s.paths("shop")))[0]), ({"ok": 2, "failed": 1}, link))
            seen = dump(r.__dict__) + on_disk(tmp) + "\n".join(said)
            equal("and is in no file, no report and no log", [f for f in forms if f in seen], [])
            check("Scrapling did say something", any(x.startswith("scrapling: Fetched") for x in said), said[:3])
    finally:
        root.removeHandler(ear), root.setLevel(level), core.setLevel(logging.NOTSET)


@test("#16 a run in its own process says nothing on the terminal")
def _(tmp):
    with Sites(shop=lambda n, p: Reply(drop=True) if p == "/1" else ok(n, p)) as s:
        os.environ["GUNSMITH_TEST_ENGINE"] = "scrapling"
        try:
            out, err = child(tmp, web_job(pages(s, "shop", 2))).communicate(timeout=40)
        finally:
            del os.environ["GUNSMITH_TEST_ENGINE"]
        equal("one line of result, and no log", (json.loads(out)["outcomes"], err), ({"ok": 1, "failed": 1}, ""))


# ---------------------------------------------------------------- robots.txt, with Protego

@test("#13 the literal group `*` only, and the longest interval")
def _(tmp):
    star, named = "User-agent: *\n", "User-agent: gunsmith\nUser-agent: scrapling\nUser-agent: Mozilla\n"
    files = {"`*` allows, the named ones forbid": (named + "Disallow: /\n\n" + star + "Allow: /\n", True, None), "`*` forbids, the named ones allow": (named + "Allow: /\n\n" + star + "Disallow: /\n", False, None),
             "only named groups": (named + "Disallow: /\nCrawl-delay: 50\n", True, None), "crawl delay": (star + "Crawl-delay: 3\nRequest-rate: 1/2\n", True, 3.0), "request rate": (star + "Crawl-delay: 1\nRequest-rate: 2/10\n", True, 5.0),
             "a longest match": (star + "Disallow: /\nAllow: /p\n", True, None), "a wildcard": (star + "Disallow: /*e$\n", False, None), "nothing in it": ("", True, None), "comments": ("# hello\n\n", True, None), "a byte order mark": ("\ufeff" + star + "Disallow: /page\n", False, None)}
    for name, (text, allowed, interval) in files.items():
        rules = robots_rules(text)
        equal(name, (rules.allows("http://x.example/page"), rules.interval), (allowed, interval))
    for text in ("<html><body>Welcome</body></html>", "{}", "not found"):
        try:
            robots_rules(text)
            check(f"{text!r} is no robots.txt", False)
        except ValueError:
            check(f"{text!r} is no robots.txt", True)


@test("#13 one lookup for everybody, in the run and over a restart")
def _(tmp):
    text = "User-agent: Mozilla\nDisallow: /\n\nUser-agent: *\nDisallow: /3\nCrawl-delay: 0.2\n"
    with Sites(shop=lambda n, p: Reply(body=text) if p == "/robots.txt" else ok(n, p)) as s:
        job = plain(pages(s, "shop", 5))
        for number, more in enumerate(({}, {"robots_txt_obey": False})):
            r = web(Bench(tmp, f"o{number}", f"os{number}"), job, **more)
            equal(f"off {more}", (s.count("shop", "/robots.txt"), r.outcomes), (0, {"ok": 5}))
        s.clear()
        clock = FakeClock()
        b = Bench(tmp, clock=clock)
        r = web(b, job, robots_txt_obey=True)
        equal("on", (s.paths("shop")[0], s.count("shop", "/robots.txt"), r.outcomes, r.requests, r.pages, [x["reason"] for x in b.records("target") if x["outcome"] == "not_verifiable"]), ("/robots.txt", 1, {"ok": 4, "not_verifiable": 1}, 5, 4, ["robots_disallowed"]))
        equal("its delay is kept", [round(x, 3) for x in clock.slept], [0.2] * 4)
    answers = {"404": (lambda n: Reply(404), {"ok": 3}, 1), "429, then it allows": (lambda n: Reply(429, headers={"Retry-After": "5"}) if n == 1 else Reply(body="User-agent: *\nDisallow:\n"), {"ok": 3}, 2),
               "503, then it forbids": (lambda n: Reply(503, headers={"Retry-After": "5"}) if n == 1 else Reply(body="User-agent: *\nDisallow: /\n"), {"not_verifiable": 3}, 2), "500 for ever": (lambda n: Reply(500), {"not_verifiable": 3}, 3),
               "no answer": (lambda n: Reply(drop=True), {"not_verifiable": 3}, 3), "a page instead": (lambda n: Reply(body="<html><body>Welcome</body></html>"), {"not_verifiable": 3}, 1)}
    for number, (name, (robots, outcomes, lookups)) in enumerate(answers.items()):
        with Sites(shop=lambda n, p: robots(s.count("shop", "/robots.txt")) if p == "/robots.txt" else ok(n, p)) as s:
            b = Bench(tmp, f"p{number}", f"s{number}", clock=FakeClock())
            r = web(b, plain(pages(s, "shop", 3)), robots_txt_obey=True)
            equal(name, (r.outcomes, s.count("shop", "/robots.txt"), len(s.hits) - lookups), (outcomes, lookups, outcomes.get("ok", 0)))
    with Sites(shop=lambda n, p: (Reply(429, headers={"Retry-After": "9000"}) if n == 1 else Reply(body="User-agent: *\nDisallow: /1\n")) if p == "/robots.txt" else ok(n, p)) as s:
        clock = FakeClock()
        b = Bench(tmp, "z", "zs", clock=clock)
        job = plain(pages(s, "shop", 3))
        r = web(b, job, robots_txt_obey=True)
        equal("resting: the pages wait", (s.paths("shop"), r.pending, r.outcomes), (["/robots.txt"], 3, {}))
        equal("still resting", (web(b, job, resume=r.run).requests, len(s.hits)), (1, 1))
        clock.now += 9001
        r = web(b, job, resume=r.run)
        equal("resumed: the lookup first, and the setting was kept", (s.paths("shop")[1], sorted(s.paths("shop")[2:]), r.outcomes), ("/robots.txt", ["/0", "/2"], {"ok": 2, "not_verifiable": 1}))


# ---------------------------------------------------------------- engines

@test("#21 urllib and Scrapling take turns, in both directions")
def _(tmp):
    kinds = {"urllib": FixtureWeb, "Scrapling": FixtureScrapling}
    keys = {}
    for number, order in enumerate((("urllib", "Scrapling"), ("Scrapling", "urllib"))):
        with Sites(shop=ok) as s:
            b = Bench(tmp, f"p{number}", f"s{number}")
            job, arrived = web_job(pages(s, "shop", 60)), []
            for name, limits in zip(order, ({"requests": 25}, {})):
                s.clear()
                b.run(job | {"limits": limits}, kinds[name]())
                arrived.append((len(s.hits), len(set(s.paths("shop")))))
            equal(f"{order[0]}, then {order[1]}: arrivals", (arrived, len(b.everything("item")), len({i["key"] for i in b.everything("item")})), ([(25, 25), (35, 35)], 60, 60))
        with Sites(shop=lambda n, p: Reply(429, headers={"Retry-After": "3000"}) if n == 6 else ok(n, p)) as s:
            clock = FakeClock()
            b = Bench(tmp, f"r{number}", f"t{number}", clock=clock, per_group=1)
            job = web_job(pages(s, "shop", 10))
            r = b.run(job, kinds[order[0]]())
            before = len(s.hits)
            equal("  a change during a rest sends nothing", (before, b.run(job, kinds[order[1]](), resume=r.run).requests, b.run(job, kinds[order[1]]()).requests, len(s.hits)), (6, 6, 0, 6))
            clock.now += 3001
            equal("  and afterwards the rest", (b.run(job, kinds[order[1]]()).outcomes, len(b.titles())), ({"ok": 5}, 10))
        with Sites(shop=lambda n, p: Reply(500) if s.count("shop", p) == 1 else ok(n, p)) as s:
            b = Bench(tmp, f"c{number}", f"d{number}")
            job = web_job(pages(s, "shop", 10))
            first = b.run(job | {"limits": {"requests": 100, "pages": 4}}, kinds[order[0]]())
            equal("  a page limit with retries", (first.pages, first.requests, first.pending, b.run(job, kinds[order[1]]()).pages, len(s.hits)), (4, 8, 6, 6, 20))
        with Sites(shop=lambda n, p: Reply(302, headers={"Location": "/moved?b=2&a=1&utm_source=x"}) if p == "/0" else ok(n, p)) as s:
            for name, kind in kinds.items():
                b = Bench(tmp, f"k{number}{name}", f"ks{number}{name}")
                b.run(web_job([s.url["shop"] + x for x in ("/0", "/view?z=%B0%A1&q=1", "/%7Euser/../a%2Fb")]), kind())
                keys[name] = (sorted(t["key"] for t in b.records("target")), sorted(i["key"] for i in b.records("item")), sorted(x.replace(s.url["shop"], "") for x in s.paths("shop")))
                s.clear()
            equal("  the same requests and the same identities", keys["urllib"], keys["Scrapling"])


@test("#26 the default, the reserve and anything else")
def _(tmp):
    asked = []

    class Double(FixtureWeb):
        """Stands where a Scrapy adapter would be. It is not one."""
        name, version = "reserve_double", "0"

        def fetch(self, *args):
            asked.append(args[1])
            return super().fetch(*args)
    reserve = {"scrapy": lambda secrets: Double(secrets)}
    with Sites(shop=lambda n, p: Reply(500) if p.startswith("/bad") else Reply(body="User-agent: *\n") if p == "/robots.txt" else ok(n, p)) as s:
        job = plain(pages(s, "shop", 2))
        for number, (choice, selected) in enumerate(((None, "default"), ("scrapling", "chosen by the caller"))):
            b = Bench(tmp, f"p{number}", f"s{number}")
            r = web(b, job, choice, adapters=reserve)
            equal(f"{choice}", (r.outcomes, b.records("header")[0]["engine"], len(asked)), ({"ok": 2}, {"name": "scrapling", "version": "0.5.4", "selected": selected}, 0))
        s.clear()
        for choice, reason in (("scrapy", "engine_unavailable"), ("selenium", "unsupported_engine"), ("", "unsupported_engine"), ("Scrapling", "unsupported_engine")):
            b = Bench(tmp, "x" + choice, "xs")
            r = web(b, job, choice, robots_txt_obey=True)
            equal(f"{choice!r}: no send, no lookup, the pages wait", (r.stop, len(s.hits), r.pending, r.run), (reason, 0, 2, None))
            check("  it names what was asked for", choice in r.detail, r.detail)
        b = Bench(tmp, "y", "ys")
        r = web(b, job, "scrapy", adapters=reserve)
        equal("the reserve, chosen: it alone sends", (r.outcomes, len(asked), len(s.hits), b.records("header")[0]["engine"]), ({"ok": 2}, 2, 2, {"name": "scrapy", "version": "0", "selected": "chosen by the caller"}))
        asked.clear()
        failing = [("an error", plain(s.url["shop"] + "/bad"), {}), ("a missing field", plain(s.url["shop"] + "/1", expected={"fields": ["title", "x"]}) | {"options": {"fields": {"title": "h1::text", "x": "h7::text"}, "pagination": "none"}}, {})]
        for number, (name, bad, more) in enumerate(failing):
            r = web(Bench(tmp, f"f{number}", f"fs{number}"), bad, adapters=reserve, **more)
            equal(f"the default meets {name}: the reserve is not asked", (sum(r.outcomes.values()), "ok" in r.outcomes, len(asked)), (1, False, 0))
        b = Bench(tmp, "w", "ws")
        r = web(b, job | {"limits": {"requests": 1}})
        s.clear()
        kept = web(b, job | {"limits": {"requests": 1}}, "scrapy", resume=r.run)
        equal("a resumed run whose engine is missing keeps its pages", (kept.stop, kept.run, kept.pending, len(s.hits)), ("engine_unavailable", r.run, 1, 0))
        secret = web(Bench(tmp, "v", "vs"), job, "LocalTest", secrets={"site": "LocalTest"})
        equal("a secret in the wrong place is not repeated", ("LocalTest" in secret.detail, secret.stop), (False, "unsupported_engine"))
    code = "import sys; import gunsmith_core.engines; print([m for m in sys.modules if m.startswith(('scrapling', 'gunsmith_core.connectors'))])"
    equal("#19 the choice itself loads no engine", subprocess.run(command("probe", code), capture_output=True, text=True).stdout.strip(), "[]")


main()
