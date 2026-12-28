"""HTTP connection and request-accounting regressions."""

from collections import Counter

from harness import check, equal, main, test
from bench import Bench, FakeClock, cli, on_disk, star, web_job
from fake_sites import Reply, Sites, detail, listing
from fixture_connectors import FixtureWeb
from gunsmith_core.connector import Item, Target
from gunsmith_core.keys import BadUrl, normalize_url, request_url, tidy_url
from gunsmith_core.optout import OptOut

ok = lambda n, path: Reply(body=detail("T " + path))
pages = lambda sites, name, n, start=0: [f"{sites.url[name]}/{i}" for i in range(start, start + n)]


# ---------------------------------------------------------------- B01

@test("B01 #11 a server that hangs up on an open connection: every arrival is one of ours")
def _(tmp):
    with Sites(shop=lambda n, p: Reply(drop=True) if p == "/bad" else ok(n, p)) as s:
        b = Bench(tmp, per_group=1)
        r = b.run(web_job([s.url["shop"] + x for x in ("/a", "/bad", "/c")]))
        equal("arrivals, counted", (Counter(s.paths("shop")), r.requests, r.outcomes), (Counter({"/bad": 3, "/a": 1, "/c": 1}), 5, {"ok": 2, "failed": 1}))
    with Sites(shop=lambda n, p: Reply(drop=True) if int(p[1:]) % 3 == 2 else ok(n, p)) as s:
        b = Bench(tmp, "q", "qs", per_group=2)
        r = b.run(web_job(pages(s, "shop", 24), limits={"requests": 20}))
        equal("#6 a limit of 20: arrivals, counted, stop", (len(s.hits), r.requests, r.stop), (20, 20, "request_limit"))
        r = b.run(web_job(pages(s, "shop", 24)))
        equal("  and the next run", len(s.hits), 20 + r.requests)
    with Sites(shop=lambda n, p: Reply(429, headers={"Retry-After": "50"}) if n == 3 else Reply(drop=True) if n in {2, 5} else ok(n, p)) as s:
        r = Bench(tmp, "z", "zs", clock=FakeClock(), per_group=1).run(web_job(pages(s, "shop", 4)))
        equal("a rest among them", (len(s.hits), r.outcomes), (r.requests, {"ok": 4}))


@test("B01 #18 one look of a correction is one arrival, after a lookup on the same connection")
def _(tmp):
    asks = '<html><head><title>Verify</title></head><body><p>Please verify you are human</p><div class="g-recaptcha"></div></body></html>'
    up = [True]
    with Sites(gate=lambda n, p: Reply(body="User-agent: *\nDisallow:\n") if p == "/robots.txt" else Reply(200, asks) if up[0] else Reply(drop=True)) as s:
        b = Bench(tmp, "p", "ps", per_group=1)
        job, robots = web_job(pages(s, "gate", 3)), {"robots_txt_obey": True, "robots_parser": star}
        b.run(job, **robots)
        c = b.state.checks()[0]
        cli(tmp, "bot-check", "correct", s.url["gate"][7:], str(c.id), typed="a shop\nseen\nyes\n", state="ps")
        up[0] = False
        s.clear()
        b.run(job, **robots), b.run(job, **robots)
        equal("arrivals and result", (s.paths("gate"), b.state.corrections()[0].result), (["/robots.txt", "/0"], "failed/connection"))


# ---------------------------------------------------------------- B02

@test("B02 #20 #25 a next page whose address holds a space")
def _(tmp):
    rows = lambda *ids: "".join(f'<li data-id="{i}" data-title="t{i}"></li>' for i in ids)

    def shop(n, p):
        second = "page=2" in p
        return Reply(body=f'<ul id="list">{rows(4, 5, 6) if second else rows(1, 2, 3)}</ul>' + ("" if second else f'<a rel="next" href="{link}">next</a>'))
    for number, (link, sent) in enumerate({"/s?q=blue vase&amp;page=2": "/s?q=blue%20vase&page=2", " /s?q=blue%20vase&amp;page=2\n": "/s?q=blue%20vase&page=2", "/s/blue vase?page=2": "/s/blue%20vase?page=2", "/s?q=블루&amp;page=2": "/s?q=%EB%B8%94%EB%A3%A8&page=2", "\\s\\x?page=2": "/s/x?page=2", "/s?q=a\tb&amp;page=2": "/s?q=ab&page=2"}.items()):
        with Sites(shop=shop) as s:
            b = Bench(tmp, f"p{number}", f"s{number}")
            r = b.run(web_job(s.url["shop"] + "/s?q=1", [s.url["shop"] + "/"], rows=True, expected={"count": 6}) | {"options": {"rows": True, "pagination": "next_link"}})
            equal(f"{link!r}", (s.paths("shop")[1:], r.outcomes, len(b.records("item"))), ([sent], {"ok": 2}, 6))


@test("B02 #20 #9 detail links and redirects with a space, and links that lead nowhere")
def _(tmp):
    links = ["/i/blue vase", "/i/red%20vase", "/i?n=a b", "mailto:a@b.example", "javascript:void(0)", "tel:+82 2 123", "#top", "http://elsewhere.example/a b", "http://[bad"]
    with Sites(shop=lambda n, p: Reply(body=listing(links)) if p == "/list" else ok(n, p)) as s:
        b = Bench(tmp)
        r = b.run(web_job(s.url["shop"] + "/list", [s.url["shop"] + "/"], detail_links="article a[href]"))
        equal("fetched", (sorted(set(s.paths("shop")) - {"/list"}), r.outcomes), (["/i/blue%20vase", "/i/red%20vase", "/i?n=a%20b"], {"ok": 4}))
        equal("counted as leading elsewhere", [e["count"] for e in b.records("event") if e.get("reason") == "link_out_of_scope"], [5])
    with Sites(shop=lambda n, p: Reply(body=listing(["\\i\\1", " ../i/2 "])) if p == "/dir/list" else ok(n, p)) as s:
        r = Bench(tmp, "d", "ds").run(web_job(s.url["shop"] + "/dir/list", [s.url["shop"] + "/"], detail_links="article a[href]"))
        equal("from a list in a folder", (sorted(s.paths("shop")), r.outcomes), (["/dir/list", "/i/1", "/i/2"], {"ok": 3}))

    class Raw(FixtureWeb):                              # a connector that hands on what it found
        def parse(self, job, target, answer):
            if target.role == "seed":
                yield Target(answer.url.rsplit("/", 1)[0] + "/i/blue vase?q=블루")
            yield Item({"title": "x"})
    with Sites(shop=ok) as s:
        r = Bench(tmp, "r", "rs").run(web_job(s.url["shop"] + "/list"), Raw())
        equal("the core reads them so for every connector", (s.paths("shop")[1:], r.outcomes), (["/i/blue%20vase?q=%EB%B8%94%EB%A3%A8"], {"ok": 2}))
    with Sites(shop=lambda n, p: Reply(302, headers={"Location": "/new place?a=b c"}) if p == "/old" else ok(n, p)) as s:
        r = Bench(tmp, "q", "qs").run(web_job(s.url["shop"] + "/old"))
        equal("a redirect", (s.paths("shop"), r.outcomes), (["/old", "/new%20place?a=b%20c"], {"ok": 1}))
    with Sites(shop=lambda n, p: Reply(302, headers={"Location": "/목록?q=블루".encode().decode("latin-1")}) if p == "/old" else ok(n, p)) as s:
        r = Bench(tmp, "w", "ws").run(web_job(s.url["shop"] + "/old"))
        equal("a redirect in Korean letters", (s.paths("shop")[1:], r.outcomes), (["/%EB%AA%A9%EB%A1%9D?q=%EB%B8%94%EB%A3%A8"], {"ok": 1}))


@test("B02 #25 what stays out of reach leaves the page unfinished, under its own name")
def _(tmp):
    with Sites(shop=lambda n, p: Reply(body=listing([f"{s.url['shop'].replace('http://', 'http://user:pw@')}/a", "/b"])) if p == "/list" else ok(n, p)) as s:
        b = Bench(tmp)
        job = web_job(s.url["shop"] + "/list", [s.url["shop"] + "/"], detail_links="article a[href]")
        r = b.run(job)
        t = next(t for t in b.records("target") if t["role"] == "seed")
        equal("a link of this site that may not be asked for as it is", (t["outcome"], t["reason"], r.outcomes, [e["count"] for e in b.records("event") if e.get("reason") == "link_unreadable"]), ("not_verifiable", "link_unreadable", {"ok": 1, "not_verifiable": 1}, [1]))
        check("its password is not written", "user:pw" not in on_disk(tmp))
        equal("the list is read again", b.run(job).requests, 1)
    rows = '<ul id="list"><li data-id="1" data-title="t"></li></ul><a rel="next" href="{}">next</a>'
    with Sites(other=ok) as s:
        for number, (place, optout) in enumerate((("elsewhere", None), ("a site of its own", None), ("/people/bea?page=2", OptOut(["bea"])))):
            s.add(f"shop{number}", lambda n, p: Reply(body=rows.format(s.url["other"] + "/2" if place == "elsewhere" else "http://[bad" if place.startswith("a site") else place)))
            url = s.url[f"shop{number}"]
            b = Bench(tmp, f"n{number}", f"ns{number}")
            b.run(web_job(url + "/l", [url + "/"], rows=True) | {"options": {"rows": True, "pagination": "next_link"}}, optout=optout)
            t = b.records("target")[0]
            equal(f"a list that goes on {place}", (t["outcome"], t["reason"], len(b.records("item")), s.count("other")), ("not_verifiable", "next_page_out_of_reach", 1, 0))


@test("B02 addresses as a browser reads them")
def _(tmp):
    same = {"http://x.example/a b": "http://x.example/a%20b", " http://x.example/a\n": "http://x.example/a", "http://x.example\\a\\b?c=\\d": "http://x.example/a/b?c=%5Cd", "http://x.example/a?b=c d#e f": "http://x.example/a?b=c%20d", "http://x.example/가?나=다": "http://x.example/%EA%B0%80?%EB%82%98=%EB%8B%A4", "ht\ntp://x.example/a": "http://x.example/a"}
    for raw, wanted in same.items():
        equal(repr(raw), (request_url(tidy_url(raw)), normalize_url(tidy_url(raw)) == normalize_url(wanted)), (request_url(wanted), True))
    equal("the page's own charset counts for a query, not for a path", request_url(tidy_url("http://x.example/가?q=가", "euc-kr")), "http://x.example/%EA%B0%80?q=%B0%A1")
    for charset in ("utf-8-sig", "utf-16", "no-such-thing"):
        equal(f"a page in {charset}: as UTF-8, and nothing in front of it", request_url(tidy_url("http://x.example/?q=가", charset)), "http://x.example/?q=%EA%B0%80")
    equal("what it cannot hold", request_url(tidy_url("http://x.example/?q=가😀", "euc-kr")), "http://x.example/?q=%B0%A1%26%23128512%3B")
    for raw in ("mailto:a b@c", "javascript:a b", "data:text/plain,a b"):
        equal(f"{raw!r} is left alone", tidy_url(raw), raw)
    for raw in ("http://x.example/a b", "http://x.example\\a"):
        try:
            normalize_url(raw)
            check(f"{raw!r} is still no address for a job or a scope", False)
        except BadUrl:
            check(f"{raw!r} is still no address for a job or a scope", True)


main()
