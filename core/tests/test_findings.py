"""Edge cases in request handling, erasure and reporting."""

import json
from urllib.parse import quote

from harness import check, equal, main, test
from bench import Bench, FakeClock, child, finished, on_disk, star, web_job
from fake_sites import Reply, Sites, detail, listing
from fixture_connectors import FixtureWeb
from gunsmith_core.connector import FAR, Item
from gunsmith_core.deletion import forget
from gunsmith_core.job import Grant
from gunsmith_core.keys import digest, normalize_url, site_group
from gunsmith_core.optout import OptOut
from gunsmith_core.policy import Permit
from gunsmith_core.secrets import Scrubber

ok = lambda n, path: Reply(body=detail("T " + path))
pages = lambda sites, name, n, start=0: [f"{sites.url[name]}/{i}" for i in range(start, start + n)]


# ---------------------------------------------------------------- V01, V02

def beside(tmp, name, bad, wanted, connector=None, clock=None, **more):
    """One bad answer next to six good pages: the bad one gets a record, the others are fetched, the run ends well."""
    with Sites(bad=lambda n, p: bad(p) if callable(bad) else bad, good=ok) as s:
        b = Bench(tmp, name, name + "s", clock=clock or FakeClock(), per_group=1)
        job = web_job([s.url["bad"] + "/x"] + pages(s, "good", 6))
        try:
            r = b.run(job, connector() if connector else None, **more)
        except Exception as exc:                        # noqa: BLE001 - this is the finding
            check(f"{name}: the run goes on", False, f"{type(exc).__name__}: {exc}")
            return None
        t = next(t for t in b.records("target") if t["source"]["url"].startswith(s.url["bad"]))
        equal(name, ((t["outcome"], t["reason"]), r.outcomes.get("ok") - (wanted[0] == "ok"), len(b.records("footer"))), (wanted, 6, 1))
        return b, job, s


@test("V01 V02 #1 #24 a wait beyond every calendar rests that site, now and in later runs")
def _(tmp):
    for number, value in enumerate(("99999999999999", "1782000000000", "99999999999", "9" * 400, "Fri, 31 Dec 9999 23:59:59 -2359", "Sat, 01 Jan 0001 00:00:00 +2359", "Fri, 31 Dec 99999999999999999999 23:59:59 GMT")):
        got = beside(tmp, f"w{number}", Reply(429, headers={"Retry-After": value}), ("blocked", "rate_limited"))
        if got:
            check("  what is stored is a time that exists", got[0].state.group(site_group(got[1]["seeds"][0]).id).until <= FAR)
    with Sites(bad=ok, good=ok) as s:
        for number, far in enumerate((1e14, float("inf"), 4e11)):       # as an older version stored it
            b = Bench(tmp, f"s{number}", f"ss{number}", clock=FakeClock())
            group = site_group(s.url["bad"])
            g = b.state.group(group.id)
            g.provider_until = far
            b.state.save(group, g)
            r = b.run(web_job(pages(s, "bad", 2) + pages(s, "good", 3)))
            equal(f"stored {far:g}: that site waits, the other does not", (r.outcomes, r.pending, s.count("bad"), r.sites[group.label]["free_at"][:4]), ({"ok": 3}, 2, 0, "9999"))


@test("V01 #9 #13 a redirect that leads to no address")
def _(tmp):
    for number, place in enumerate(("http://[bad", "http://x:99999999/", "//[", "http://a b/")):
        with Sites(good=ok, bad=lambda n, p: Reply(302, headers={"Location": place})) as s:
            b = Bench(tmp, f"p{number}", f"s{number}", per_group=1)
            try:
                r = b.run(web_job([s.url["bad"] + "/x"] + pages(s, "good", 6)))
                equal(f"{place!r}", (r.outcomes, s.count("bad")), ({"ok": 6, "not_verifiable": 1}, 1))
                r = Bench(tmp, f"q{number}", f"t{number}", per_group=1).run(web_job([s.url["bad"] + "/x"]), robots_txt_obey=True, robots_parser=star)
                equal("  on a robots lookup", r.outcomes, {"not_verifiable": 1})
            except Exception as exc:                    # noqa: BLE001
                check(f"{place!r}: the run goes on", False, f"{type(exc).__name__}: {exc}")


@test("V01 #25 text that cannot be decoded or parsed")
def _(tmp):
    page = detail("Good title")
    kind = lambda charset: {"Content-Type": f"text/html; charset={charset}"}
    for number, charset in enumerate(("undefined", "idna", "punycode", "nonsense", "base64", "utf-16")):
        fine = charset not in {"utf-16"}
        beside(tmp, f"c{number}", Reply(200, page, kind(charset)), ("ok", None) if fine else ("not_verifiable", "missing_field"))
    beside(tmp, "gone", Reply(404, page, kind("undefined")), ("absent", "not_found"))
    beside(tmp, "robots", lambda p: Reply(200, "User-agent: *\nDisallow:\n", {"Content-Type": "text/plain; charset=undefined"}) if p == "/robots.txt" else ok(0, p), ("ok", None), robots_txt_obey=True, robots_parser=star)

    class NoParser(FixtureWeb):                         # so that only the core reads the markup
        def parse(self, job, target, answer):
            yield Item({"title": "from elsewhere"})
    for number, odd in enumerate(("<![x[ y ]]>", "<![ endif]-->", "<!DOCTYPE [<!ELEMENT", "<![CDATA[ a", "<!", "<a <b <c")):
        beside(tmp, f"m{number}", Reply(200, detail("x", odd)), ("ok", None), NoParser)


@test("V01 #25 half a character in a value or in an identity")
def _(tmp):
    class Half(FixtureWeb):
        where = "title"

        def parse(self, job, target, answer):
            yield Item({"title": "cut \ud83d" if self.where == "title" and target.url.endswith("/x") else "T", "n": target.url})

        def item_id(self, item, target):
            return [target.url + ("\udc00" if self.where == "id" else "")]
    for where in ("title", "id"):
        got = beside(tmp, where, ok(0, "/x"), ("ok", None), type("H", (Half,), {"where": where}))
        if got:
            equal("  what is kept", sorted({r["data"]["title"] for r in got[0].records("item")}), ["T", "cut \ufffd"] if where == "title" else ["T"])


@test("V01 #1 #25 a fault anywhere in reading one answer stays with that answer")
def _(tmp):
    class Trap(str):
        def __str__(self):
            raise RuntimeError("synthetic")

    class Odd(FixtureWeb):
        def parse(self, job, target, answer):
            yield Item({"title": Trap("x") if target.url.endswith("/x") else "T"})
    with Sites(shop=lambda n, p: Reply(body=detail("T"), delay=0.03)) as s:
        class Often(FixtureWeb):
            def parse(self, job, target, answer):
                yield Item({"title": Trap("x") if int(target.url.rsplit("/", 1)[1]) < 4 else "T"})
        b = Bench(tmp, "often", "oftens", per_group=1)
        r = b.run(web_job(pages(s, "shop", 12)), Often())
        equal("four faults do not open the way for two requests at once", (r.outcomes, s.peak["shop"]), ({"failed": 4, "ok": 8}, 1))
    got = beside(tmp, "trap", ok(0, "/x"), ("failed", "callback_error"), Odd)
    if got:
        b, job, _ = got
        equal("  the site is not in the way of the next run", (b.group(type("S", (), {"url": {"bad": job["seeds"][0].rsplit("/", 1)[0]}}), "bad").until, len(b.everything("item"))), (0.0, 6))


# ---------------------------------------------------------------- V03-V06, N1, N3

@test("V03 #8 #21 addresses that differ in a value that is no UTF-8 are different pages")
def _(tmp):
    links = ["/s?k=%B0%A1", "/s?k=%B0%A2", "/s?k=%B3%AA", "/s?k=%EA%B0%80", "/s?k=%EA%B0%81"]
    with Sites(shop=lambda n, p: Reply(body=listing(links)) if p == "/list" else ok(n, p)) as s:
        b = Bench(tmp)
        r = b.run(web_job(s.url["shop"] + "/list", detail_links="article a[href]"))
        equal("each is fetched, as it was written", (sorted(p for p in s.paths("shop") if p != "/list"), r.outcomes), (sorted(links), {"ok": 6}))
    same = {"http://x.example/a?b=1&a=%7e": "http://x.example/a?a=~&b=1", "http://x.example/?q=a+b": "http://x.example/?q=a%20b", "http://x.example/?q=%ea%b0%80": "http://x.example/?q=%EA%B0%80", "http://x.example/?k=%b0%a1&utm_source=1": "http://x.example/?k=%B0%A1"}
    for one, two in same.items():
        equal(f"still one address: {one}", normalize_url(one), normalize_url(two))
    equal("and identities from before are the same", digest("target", "p", "j", normalize_url("http://x.example/s?k=가&b=1+2")), digest("target", "p", "j", "http://x.example/s?b=1+2&k=%EA%B0%80"))


@test("V04 #15 an opted-out number")
def _(tmp):
    class Json(FixtureWeb):
        content_types = ("application/json",)

        def parse(self, job, target, answer):
            for row in json.loads(answer.text):
                yield Item(row)
    rows = [{"id": 1, "title": "a", "account": 481516}, {"id": 2, "title": "b", "account": 99}, {"id": 3, "title": "c", "account": 4815160}, {"id": 4, "title": "d", "account": 481516.0}, {"id": 5, "title": "e", "owner": {"ids": [7, 481516]}}, {"id": 6, "title": "f", "account": True}]
    with Sites(api=lambda n, p: Reply(body=json.dumps(rows), headers={"Content-Type": "application/json"})) as s:
        b = Bench(tmp)
        b.run(web_job(s.url["api"] + "/a"), Json(), optout=OptOut(["481516"]))
        equal("is not written, wherever it stands", sorted(i["data"]["title"] for i in b.records("item")), ["b", "c", "f"])
        b = Bench(tmp, "q", "qs")
        b.run(web_job(s.url["api"] + "/a"), Json())
        equal("forget finds it", (forget("481516", b.storage, b.state)["items"], sorted(i["data"]["title"] for i in b.everything("item"))), (3, ["b", "c", "f"]))
        (tmp / "o.json").write_text("[481516]")
        equal("a list of numbers can be read", OptOut.load(tmp / "o.json").matches({"x": 481516}), True)


@test("V05 #16 a secret in every mixture of plain and encoded characters")
def _(tmp):
    secret = "Pr0be!(tok)@en*77 é/+\"\\"
    forms = {"plain": secret, "all encoded": quote(secret, safe=""), "encodeURIComponent": quote(secret, safe="!'()*"), "encodeURI": quote(secret, safe="!'()*;/?:@&=+$,#"), "lower-case hex": quote(secret, safe="").lower().replace("pr0be", "Pr0be"),
             "twice": quote(quote(secret, safe="!()*"), safe=""), "a form field": quote(secret, safe="!()*").replace("%20", "+"), "JSON": json.dumps(secret)[1:-1], "JSON without escapes": json.dumps(secret, ensure_ascii=False)[1:-1], "JSON with escaped slashes": json.dumps(secret)[1:-1].replace("/", "\\/"),
             "capital JSON escapes": json.dumps(secret)[1:-1].replace("\\u00e9", "\\u00E9"), "one letter encoded for no reason": secret.replace("P", "%50")}
    scrub = Scrubber({"site": secret, "short": "Pr0be"})
    for name, form in forms.items():
        equal(name, scrub.text(f"a{form}b"), "a__secret.site__b")
    equal("a shorter secret inside it still works alone", scrub.text("Pr0be! x"), "__secret.short__! x")
    equal("other text is left alone", scrub.text("Probe (tok) %40 77"), "Probe (tok) %40 77")
    url = "Pr0be!(tok)@en*77"
    js = quote(url, safe="!'()*")
    for number, moved in enumerate((False, True)):
        with Sites(shop=lambda n, p: ok(n, p) if p.startswith("/d") else Reply(302, headers={"Location": f"/d?t={js}"}) if moved else Reply(body=listing([f"/d?t={js}"]))) as s:
            b = Bench(tmp, f"p{number}", f"s{number}")
            r = b.run(web_job(s.url["shop"] + "/list", detail_links=not moved), FixtureWeb({"site": url}))
            seen = on_disk(tmp / f"p{number}", tmp / f"s{number}")
            equal(f"{'a redirect' if moved else 'a link'}: fetched, and nowhere on the disk", ("failed" in r.outcomes or not r.outcomes.get("ok"), [f for f in (url, js, quote(url, safe=""), "Pr0be!(tok)") if f in seen]), (False, []))


@test("V06 a limit that is no number")
def _(tmp):
    with Sites(shop=ok) as s:
        nan, inf = float("nan"), float("inf")
        for number, (limits, grant) in enumerate((({"seconds": nan}, {}), ({"seconds": inf}, {}), ({"spend": nan}, {}), ({"spend": inf}, {}), ({}, {"seconds": nan}), ({}, {"seconds": inf}))):
            s.clear()
            r = Bench(tmp, f"p{number}").run(web_job(s.url["shop"] + "/a", limits=limits), grant=Grant((s.url["shop"] + "/",), **grant))
            equal(f"{limits or grant}", (r.stop in {"invalid_job", "limits_exceed_grant"}, len(s.hits)), (True, 0))


@test("N1 N3 #15 #25 job names of dots, and what a deletion leaves in the files")
def _(tmp):
    with Sites(shop=ok) as s:
        for number, name in enumerate(("..", ".", "...", "a/../b", "%2E%2E", "a[b]*?")):
            b = Bench(tmp, f"p{number}", f"s{number}")
            job = web_job(s.url["shop"] + "/a", job=name, revisit="every_run")
            try:
                runs = [b.run(job).outcomes, b.run(job).outcomes]
            except Exception as exc:                    # noqa: BLE001
                runs = f"{type(exc).__name__}: {exc}"
            made = {p.parent.parent for p in (tmp / f"p{number}").rglob("*.jsonl") if p.name != "targets.jsonl"}
            equal(f"{name!r}: two runs, both inside the output folder", (runs, made), ([{"ok": 1}] * 2, {tmp / f"p{number}" / "output"}))
            equal("  and forget finds them", (forget(s.url["shop"] + "/a", b.storage, b.state)["items"], b.everything("item")), (1, []))
        key = digest("target", "demo", "job", normalize_url(s.url["shop"] + "/x"))
        b = Bench(tmp, "z", "zs")
        b.run(web_job(pages(s, "shop", 30) + [s.url["shop"] + "/x"]))
        check("the digest was there", key in on_disk(tmp / "z"))
        forget(s.url["shop"] + "/x", b.storage, b.state)
        equal("and is in no free page either", key in on_disk(tmp / "z", tmp / "zs"), False)


# ---------------------------------------------------------------- V07, V08

W = '<div class="g-recaptcha" data-sitekey="k"></div>'
page = lambda h1, body="", title="Shop": f"<html><head><title>{title}</title></head><body><h1>{h1}</h1>{body}</body></html>"
HOST = page("shop.example.com", '<h2>Verify you are human by completing the action below.</h2><div class="cf-turnstile"></div><p>shop.example.com needs to review the security of your connection before proceeding.</p>{}', "Just a moment...")
ASK = page("Verify you are human", W + "{}")


@test("V07 #17 a verification screen stops the site, whatever the connector took from it")
def _(tmp):
    screens = {"its heading is the name of the host": (HOST.format(""), {}), "a list job, and one link": (ASK.format('<article><a href="/privacy">Privacy</a></article>'), {"detail_links": "article a[href]"}),
               "a search box of the site above it": (ASK.format('<form role="search"><input name="q"><button>Go</button></form>'), {}), "no widget, and a link": (page("Verify you are human", '<article><a href="/help">Help</a></article>'), {"detail_links": "article a[href]"}),
               "after markup that some parsers give up on": (ASK.format("").replace("<h1>", "<![x[ y ]]><h1>"), {}),
               "with an error number and a year": (HOST.format("<p>Error 1020</p><p>© 2026 Shop</p>"), {})}
    for number, (name, (body, options)) in enumerate(screens.items()):
        for status in (200, 403, 503):
            with Sites(gate=lambda n, p: Reply(status, body)) as s:
                b = Bench(tmp, f"p{number}{status}", f"s{number}{status}", per_group=1)
                r = b.run(web_job(pages(s, "gate", 6), **options))
                equal(f"{name}, {status}", (s.count("gate"), r.outcomes, r.pending, [c.kind for c in b.state.checks()], b.records("item")), (1, {"blocked": 1}, 5, ["interactive"], []))


@test("V07 V08 #17 words that nobody knows under a title that waits: no item, no completion, and no question either, whatever a selector finds")
def _(tmp):
    body = page("Vérifiez", '<article><a href="/privacy">Confidentialité</a></article>', "Just a moment...")
    for number, options in enumerate(({}, {"detail_links": "article a[href]"})):
        with Sites(gate=lambda n, p: Reply(200, body)) as s:
            b = Bench(tmp, f"p{number}", f"s{number}", per_group=1)
            r = b.run(web_job(pages(s, "gate", 6), **options))
            equal(f"{options or 'the heading as a field'}", (s.count("gate"), r.outcomes, r.pending, b.state.checks(), b.group(s, "gate").until, [x.pages for x in b.state.suspects()], b.records("item")), (2, {"not_verifiable": 2}, 4, [], 0.0, [2], []))


@test("V07 #17 a waiting page without a widget, under the name of the host, is a passive check")
def _(tmp):
    waits = page("shop.example.com", "<h2>Checking your browser</h2><p>This process is automatic.</p>", "Just a moment...")
    for status in (200, 403, 503):
        with Sites(gate=lambda n, p: Reply(status, waits)) as s:
            b = Bench(tmp, f"p{status}", f"s{status}", per_group=1)
            r = b.run(web_job(pages(s, "gate", 6)))
            equal(f"{status}", (s.count("gate"), r.outcomes, r.pending, [c.kind for c in b.state.checks()], b.records("item")), (1, {"blocked": 1}, 5, ["passive"], []))


@test("V08 #17 ordinary pages with valid fields stay ok")
def _(tmp):
    good = {"a shirt called Are you a robot?": page("Robot T-shirt", "<p>Cotton, five sizes, 19 euro.</p>", "Are you a robot?"),
            "a vote behind a widget": page("Best vase of the year", f"<p>Three finalists.</p><form action=/v><input type=radio name=v>{W}<button>Vote</button></form>"),
            "a widget after the contact form": page("Studio Kim", f"<p>Opening hours ten to six.</p><form action=/c><input name=mail><textarea name=m></textarea><button>Send</button></form>{W}"),
            "a widget in the contact form": page("Studio Kim", f"<p>Opening hours ten to six.</p><form action=/c><input name=mail><textarea name=m></textarea>{W}<button>Send</button></form>")}
    for number, (name, body) in enumerate(good.items()):
        with Sites(shop=lambda n, p: Reply(body=body)) as s:
            b = Bench(tmp, f"p{number}", f"s{number}")
            equal(name, (b.run(web_job(pages(s, "shop", 3))).outcomes, len(b.records("item")), b.state.checks()), ({"ok": 3}, 3, []))
    song = page("Just a Moment", "<p class=note>Single by the Harbour Trio, 3:41.</p>", "Just a Moment")
    marked = song.replace("</title>", '</title><meta property="og:type" content="music.song">')
    for number, (name, body, wanted) in enumerate((("a song called Just a Moment, and one line about it: nothing tells it from a waiting page", song, ({"not_verifiable": 2}, 0, [])), ("  marked as a song", marked, ({"ok": 3}, 3, [])))):
        with Sites(shop=lambda n, p: Reply(body=body)) as s:
            b = Bench(tmp, f"q{number}", f"t{number}", per_group=1)
            equal(name, (b.run(web_job(pages(s, "shop", 3), fields={"title": "h1::text", "note": ".note::text"})).outcomes, len(b.records("item")), b.state.checks()), wanted)


# ---------------------------------------------------------------- untested until now

@test("untested: m06, m08, m12, m13 rests and refusals")
def _(tmp):
    with Sites(shop=lambda n, p: Reply(429, headers={"Retry-After": "10"}) if n <= 3 else Reply(403, detail("no"))) as s:
        clock = FakeClock()
        b = Bench(tmp, clock=clock, per_group=1)
        b.run(web_job(pages(s, "shop", 6)))
        equal("dropped by three rate limits", (s.count("shop"), b.group(s, "shop").dropped), (3, True))
        clock.now += 7201
        b.run(web_job(pages(s, "shop", 6)))
        g = b.group(s, "shop")
        equal("m06: a 403 on the probe drops it again at once", (s.count("shop"), g.dropped, round(g.local_until - clock.now)), (4, True, 7200))
    with Sites(shop=lambda n, p: Reply(429)) as s:
        clock = FakeClock()
        b = Bench(tmp, "b", "bs", clock=clock, per_group=1)
        b.run(web_job(pages(s, "shop", 3)))
        equal("m08: a 429 that names no time rests two hours", (s.count("shop"), round(b.group(s, "shop").until - clock.now)), (1, 7200))
    said = iter((Reply(body="User-agent: *\nDisallow:\n"), Reply(429, headers={"Retry-After": "10"}), Reply(body="User-agent: *\nDisallow:\n")))
    with Sites(shop=lambda n, p: next(said) if p == "/robots.txt" else Reply(429, headers={"Retry-After": "10"})) as s:
        clock = FakeClock()
        b = Bench(tmp, "c", "cs", clock=clock, per_group=1, max_wait=0.0)
        seen = []
        for limit in (2, 1, 1):                         # a page is refused, then the lookup, then the lookup is good
            b.run(web_job(pages(s, "shop", 2), limits={"requests": limit}), robots_txt_obey=True, robots_parser=star)
            g = b.group(s, "shop")
            seen.append((s.paths("shop")[-1], g.strikes, g.policy_strikes, g.needs_probe))
            clock.now += 11
        equal("m12: a good lookup takes back its own strike and not that of a page", seen, [("/0", 1, 0, True), ("/robots.txt", 1, 1, True), ("/robots.txt", 1, 0, True)])
    with Sites(shop=lambda n, p: Reply(403, detail("no"), {"Retry-After": "900"})) as s:
        clock = FakeClock()
        b = Bench(tmp, "d", "ds", clock=clock, per_group=1)
        b.run(web_job(pages(s, "shop", 3)))
        equal("m13: a wait that comes with a refusal is kept", (s.count("shop") >= 1, round(b.group(s, "shop").provider_until - clock.now) in range(1, 901)), (True, True))


@test("untested: m15, m16, m17, m18, m26 resumed limits, a used group, links between pages")
def _(tmp):
    with Sites(shop=ok, busy=lambda n, p: Reply(429, headers={"Retry-After": "100"}) if n in {1, 3} else ok(n, p)) as s:
        job = web_job(pages(s, "shop", 10))
        b = Bench(tmp, "a", "as")
        r = b.run(job, grant=Grant((s.url["shop"] + "/",), requests=4))
        equal("m15: a resumed run keeps its smaller limit", (b.run(job, grant=Grant((s.url["shop"] + "/",), requests=400), resume=r.run).requests, s.count("shop")), (4, 4))
        s.clear()
        clock = FakeClock()
        b = Bench(tmp, "b", "bs", clock=clock, delay=30.0, per_group=1)
        job = web_job(pages(s, "shop", 10), limits={"seconds": 100})
        r = b.run(job)
        first = s.count("shop")
        b.run(job, resume=r.run)
        check("m16: and the time that is used up", first == 4 and s.count("shop") <= first + 1 and b.records("footer")[-1]["seconds"] <= 100, (first, s.count("shop")))
        clock = FakeClock()
        b = Bench(tmp, "c", "cs", clock=clock, per_group=1, max_wait=150.0)
        job = web_job(pages(s, "busy", 4))
        r = b.run(job)
        used, before = b.records("footer")[-1]["waited"], s.count("busy")
        r = b.run(job, resume=r.run)
        equal("m17: and the waiting", (round(used), before, s.count("busy") - before, r.stop, r.pending), (100, 3, 0, "resting", 1))
        b = Bench(tmp, "d", "ds")
        lock = b.state.lock_for(site_group(s.url["shop"]))
        lock.acquire()
        r = b.run(web_job(pages(s, "shop", 2)))
        equal("m18: a site in use is an event", ([(e["event"], e["reason"], e["group"]) for e in b.records("event") if e.get("group")], r.pending), ([("stop", "group_in_use", s.url["shop"][7:])], 2))
        lock.release()
    with Sites(shop=lambda n, p: Reply(body=listing(["/a", "/b"])) if p == "/list" else ok(n, p)) as s:
        b = Bench(tmp, "e", "es")
        b.run(web_job(s.url["shop"] + "/list", detail_links="article a[href]"))
        count = lambda: b.storage.ledger._one("SELECT COUNT(*) FROM children")[0]
        before = count()
        forget(s.url["shop"] + "/a", b.storage, b.state)
        equal("m26: a forgotten page is no child any more", (before, count()), (2, 1))
        forget(s.url["shop"] + "/list", b.storage, b.state)
        equal("  and a forgotten list no parent", count(), 0)


main()
