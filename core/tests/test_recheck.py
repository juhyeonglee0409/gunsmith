"""Regressions for recovery and scrubbing."""

import json
import re
import time
from urllib.parse import quote

from harness import check, equal, main, test
from bench import Bench, FakeClock, child, cli, dump, killed, on_disk, web_job
from fake_sites import Reply, Sites, detail
from fixture_connectors import FixtureSearch, FixtureWeb
from gunsmith_core.connector import Evidence, Heard, Item, Target
from gunsmith_core.job import Grant
from gunsmith_core.keys import LimitGroup
from gunsmith_core.outcomes import Signal
from gunsmith_core.state import SharedState

ok = lambda n, path: Reply(body=detail("T " + path))
JSON = {"Content-Type": "application/json"}
FOUND = json.dumps({"organic": [{"link": "https://m.example/a", "title": "a"}, {"link": "https://m.example/b", "title": "b"}]})
completed = lambda b: b.storage.ledger._one("SELECT COALESCE(SUM(completed), 0) FROM targets")[0]
bills = lambda b: [tuple(r) for r in b.storage.ledger._all("SELECT amount, state FROM reservations ORDER BY id")]
charges = lambda b: [tuple(r) for r in b.state._db.execute("SELECT amount, state FROM charges ORDER BY id")]


# ---------------------------------------------------------------- R1

def search_job(url, job="search", project="demo", spend=5) -> dict:
    return {"version": 1, "project": project, "job": job, "capability": "web_search", "seeds": [url], "scope": [url], "revisit": "every_run",
            "limits": {"spend": spend}, "expected": {"fields": ["link", "title"], "count": 2, "empty_ok": False},
            "options": {"query": "q", "country": "gb", "language": "en", "page": 1, "pagination": "none"}}


def confirm(tmp, job="search"):
    return cli(tmp, "confirm", "cost", "--project", "demo", "--job", job, "--credential", "fixture-search", "main", "--ceiling", "2", "--hours", "1", typed="yes\n")[0]


@test("R1 #14 #23 an uncertain paid send is known in every storage folder")
def _(tmp):
    for number, (name, lost) in enumerate({"503": Reply(503, headers={"Retry-After": "1"}), "no answer": Reply(drop=True)}.items()):
        home = tmp / str(number)
        with Sites(api=lambda n, p: lost if n == 1 else Reply(body=FOUND, headers=JSON)) as s:
            url = s.url["api"] + "/search"
            job, ask = search_job(url), Grant((url,), cost_per_request=1)
            equal(f"{name}: confirmed", confirm(home), 0)
            # The CLI records wall time. Even a slow confirmation must predate the simulated send.
            clock = FakeClock(time.time() + 1)
            a, b = Bench(home, "a", clock=clock), Bench(home, "b", clock=clock)
            r = a.run(job, FixtureSearch(), ask)
            equal("  first store", (s.count("api"), r.stop, bills(a)), (1, "billing_uncertain", [(1000000, "uncertain")]))
            clock.now += 10
            equal("  the same store, resumed and fresh", (a.run(job, FixtureSearch(), ask, resume=r.run).requests, a.run(job, FixtureSearch(), ask).stop, s.count("api")), (1, "billing_uncertain", 1))
            r = b.run(job, FixtureSearch(), ask)
            equal("  another store", (s.count("api"), r.stop, r.requests, r.pending, r.spent), (1, "billing_uncertain", 0, 1, 0.0))
            r = b.run(job, FixtureSearch(), Grant((url,), spend=5, cost_per_request=1))
            equal("  another store with money of the caller", (s.count("api"), r.stop), (1, "billing_uncertain"))
            c = Bench(home, "c", clock=clock)
            other = Grant((url,), spend=5, cost_per_request=1)
            equal("  another job, another budget", (c.run(search_job(url, "other"), FixtureSearch(), other).outcomes, c.run(job, FixtureSearch(alias="second"), other).outcomes, s.count("api")), ({"ok": 1}, {"ok": 1}, 3))
            clock.now = time.time() + 20
            b.state._db.execute("UPDATE charges SET at=at-60")          # the moved clock ran ahead of the terminal's
            equal("  a new confirmation", confirm(home), 0)
            clock.now += 1
            r = b.run(job, FixtureSearch(), ask)
            equal("  allows one replay, and the old charge stays on record", (r.outcomes, s.count("api"), charges(b)[0]), ({"ok": 1}, 4, (1000000, "uncertain")))


@test("R1 #7 #23 a run that is killed after its paid send holds the other folders back too")
def _(tmp):
    with Sites(api=lambda n, p: Reply(body=FOUND, headers=JSON)) as s:
        url = s.url["api"] + "/search"
        job, grant = search_job(url), {"spend": 5, "cost_per_request": 1}
        check("killed", killed(child(tmp, job, "a", connector="FixtureSearch", grant=grant, kill="sent:1")))
        b = Bench(tmp, "b")
        r = b.run(job, FixtureSearch(), Grant((url,), **grant))
        equal("another store", (s.count("api"), r.stop, charges(b)), (1, "billing_uncertain", [(1000000, "reserved")]))
        a = Bench(tmp, "a")
        first = next(p.stem for p in a.storage.outputs())
        equal("the same run, resumed", (a.run(job, FixtureSearch(), Grant((url,), **grant), resume=first).stop, s.count("api")), ("billing_uncertain", 1))
        equal("is no longer waiting for its answer", charges(b), [(1000000, "uncertain")])


@test("R1 #11 #23 the other run loses its answer between our start and our first send")
def _(tmp):
    with Sites(api=lambda n, p: Reply(drop=True) if n == 1 else Reply(body=FOUND, headers=JSON)) as s:
        url = s.url["api"] + "/search"
        job, grant = search_job(url), Grant((url,), spend=5, cost_per_request=1)
        a, b = Bench(tmp, "a"), Bench(tmp, "b")
        real, went = b.state.lock_for, []

        def lock_for(group):
            if not went:
                went.append(a.run(job, FixtureSearch(), grant).stop)
            return real(group)
        b.state.lock_for = lock_for
        r = b.run(job, FixtureSearch(), grant)
        equal("arrivals, and why", (went, s.count("api"), r.stop, r.pending), (["billing_uncertain"], 1, "billing_uncertain", 1))


@test("R1 #14 certain charges do not hold anybody back")
def _(tmp):
    with Sites(api=lambda n, p: Reply(body=FOUND, headers=JSON)) as s:
        urls = [f"{s.url['api']}/search/{i}" for i in range(3)]
        job, grant = search_job(urls[0]) | {"seeds": urls, "scope": urls}, Grant(tuple(urls), spend=5, cost_per_request=1)
        a, b = Bench(tmp, "a", per_group=2), Bench(tmp, "b", per_group=2)
        equal("two stores, three paid pages each, two at a time", (a.run(job, FixtureSearch(), grant).outcomes, b.run(job, FixtureSearch(), grant).outcomes, s.count("api")), ({"ok": 3}, {"ok": 3}, 6))
        equal("on record", charges(a), [(1000000, "settled")] * 6)


# ---------------------------------------------------------------- R2

MARK = "LocalTest/Marker+77"
FORMS = (MARK, quote(MARK, safe=""), quote(MARK, safe="").lower(), quote(quote(MARK, safe=""), safe=""), json.dumps(MARK)[1:-1])


@test("R2 #16 a declared secret in the names that a connector gives")
def _(tmp):
    class Named(FixtureWeb):
        name = f"engine {MARK}"

    class Encoded(FixtureWeb):
        name = quote(MARK, safe="")

    class Label(FixtureWeb):
        def limit_group(self, target):
            return LimitGroup("site:x", f"x {MARK}")

    class Id(FixtureWeb):
        def limit_group(self, target):
            return LimitGroup(f"site:{MARK}", "x")
    with Sites(shop=ok) as s:
        for number, kind in enumerate((Named, Encoded, Label, Id)):
            b = Bench(tmp, f"p{number}", f"s{number}")
            r = b.run(web_job(s.url["shop"] + "/a"), kind({"site": MARK}))
            seen = dump(r.__dict__) + on_disk(tmp / f"p{number}", tmp / f"s{number}")
            equal(f"{kind.__name__}: refused before anything is sent", (r.run, r.stop, r.pending, s.count("shop"), [f for f in FORMS if f in seen]), (None, "secret_in_connector", 1, 0, []))

    class Later(FixtureWeb):                                # only the page that is found, or the redirect, gets the bad name
        def limit_group(self, target):
            return LimitGroup("site:x", MARK) if target.url.endswith("/late") else super().limit_group(target)
    for number, (name, first) in enumerate({"a link": Reply(body='<div id="list"><article><a href="/late">x</a></article></div>'), "a redirect": Reply(302, headers={"Location": "/late"})}.items()):
        with Sites(shop=lambda n, p: first if p == "/a" else ok(n, p)) as s:
            b = Bench(tmp, f"q{number}", f"t{number}")
            r = b.run(web_job(s.url["shop"] + "/a", detail_links=True), Later({"site": MARK}))
            seen = dump(r.__dict__) + on_disk(tmp / f"q{number}", tmp / f"t{number}")
            equal(f"{name}: not followed", (s.paths("shop"), r.outcomes, b.records("target")[0]["reason"], [f for f in FORMS if f in seen]), (["/a"], {"failed": 1}, "callback_error", []))


@test("R2 #13 #16 a connector that fails while a run starts, or on the way to robots.txt")
def _(tmp):
    from bench import star
    with Sites(shop=lambda n, p: Reply(302, headers={"Location": "/late"}) if p == "/robots.txt" else ok(n, p)) as s:
        class Failing(FixtureWeb):
            def limit_group(self, target):
                if target.url.endswith(("/late", "/b")) and self.bad:
                    raise RuntimeError(f"no group for {MARK}")
                return super().limit_group(target)
        c = Failing({"site": MARK})
        c.bad, b = False, Bench(tmp)
        b.run(web_job([s.url["shop"] + "/a", s.url["shop"] + "/b"], limits={"requests": 1}), c)
        c.bad = True
        s.clear()
        try:
            said = dump(b.run(web_job(s.url["shop"] + "/a"), c).__dict__)
        except Exception as exc:                            # noqa: BLE001 - its text is what is being checked
            said = f"{exc} {exc.__cause__} {exc.__context__ if not exc.__suppress_context__ else ''}"
        equal("at the start", ([f for f in FORMS if f in said + on_disk(tmp)], s.count("shop")), ([], 0))
        b = Bench(tmp, "q", "qs")
        r = b.run(web_job(s.url["shop"] + "/a"), c, robots_txt_obey=True, robots_parser=star)
        equal("a lookup that cannot go on", (s.paths("shop"), r.outcomes, b.records("target")[0]["reason"], [f for f in FORMS if f in on_disk(tmp)]), (["/robots.txt"], {"not_verifiable": 1}, "robots_unknown", []))


@test("R2 #16 a declared secret in what a connector says about an answer")
def _(tmp):
    facts = {"plain": MARK, "encoded": quote(MARK, safe=""), "nested": [{"deep": (MARK, 1)}], MARK: "as a name", "number": 40417777, "other": {MARK}}
    cases = {"content": (Heard(Signal.OK, None, None, facts), {"ok": 1}), "a refusal": (Heard(Signal.BLOCKED, f"refused {MARK}", None, facts), {"blocked": 1}),
             "a check": (Heard(Signal.BOT_CHECK, f"bot_check {MARK}", "interactive", facts), {"blocked": 1}), "a check of an unknown kind": (Heard(Signal.BOT_CHECK, "bot_check", MARK, facts), {"blocked": 1}),
             "an error": (Heard(Signal.CLIENT_ERROR, MARK, None, facts), {"failed": 1})}
    with Sites(shop=ok) as s:
        for number, (name, (heard, outcome)) in enumerate(cases.items()):
            class Talking(FixtureWeb):
                version = f"1 {MARK}"

                def signal(self, answer):
                    return heard
            b = Bench(tmp, f"p{number}", f"s{number}")
            r = b.run(web_job(s.url["shop"] + "/a"), Talking({"site": MARK, "pin": "40417777"}), engine={"name": "x", "note": [MARK]})
            seen = dump(r.__dict__) + on_disk(tmp / f"p{number}", tmp / f"s{number}") + cli(tmp, "bot-check", "list", state=f"s{number}")[1]
            equal(name, (r.outcomes, [f for f in (*FORMS, "40417777") if f in seen]), (outcome, []))
            e = b.records("target")[0]["evidence"]
            equal("  the evidence is still there, with placeholders", (e["plain"], e["nested"][0]["deep"][0], e["number"]), ("__secret.site__", "__secret.site__", "__secret.pin__"))
            if heard.signal is Signal.BOT_CHECK:
                held = b.state.checks()[0]
                equal("  and in the shared state", (held.kind, held.evidence["plain"], b.state.observations(held.id)[0][2]["encoded"]), ("interactive" if heard.kind == "interactive" else "passive", "__secret.site__", "__secret.site__"))

    class Child(FixtureWeb):
        def parse(self, job, target, answer):
            yield Target(target.url + "b", role=MARK)
    with Sites(shop=ok) as s:
        b = Bench(tmp, "role", "roles")
        r = b.run(web_job(s.url["shop"] + "/a"), Child({"site": MARK}))
        equal("a role that is none", (r.outcomes, s.count("shop"), [f for f in FORMS if f in on_disk(tmp / "role", tmp / "roles")]), ({"failed": 1}, 1, []))


# ---------------------------------------------------------------- R3

class Counting(FixtureWeb):
    """A list whose page says how many entries it has, whatever can be read from it."""

    def __init__(self, titles, **facts):
        super().__init__()
        self.titles, self.facts = titles, facts

    def item_id(self, item, target):
        return [item.data["title"]]

    def parse(self, job, target, answer):
        yield Evidence({"list_found": True} | self.facts)
        for title in self.titles:
            yield Item({"title": title})


@test("R3 #25 what a site says it has is not what was read from it")
def _(tmp):
    empty, bad = ("ok", "verified_empty"), ("not_verifiable", "count_mismatch")
    cases = {"says 2, expected 2, read 0": ([], 2, {"count": 2}, bad), "says 2, expected unknown, read 0": ([], None, {"count": 2}, bad), "says 2, expected 0, read 0": ([], 0, {"count": 2}, bad),
             "says 2 as text, read 0": ([], None, {"count": "2"}, bad), "says 2, expected 2, read 1": (["a"], 2, {"count": 2}, bad), "goes on elsewhere, read 0": ([], None, {"more": True}, ("not_verifiable", "empty_result")),
             "says 2, expected 2, read 2": (["a", "b"], 2, {"count": 2}, ("ok", None)), "says 90, expected 2, read 2": (["a", "b"], 2, {"count": 90}, ("ok", None)), "says 90, expected unknown, read 1": (["a"], None, {"count": 90}, ("ok", None)),
             "says nothing, expected 2, read 0": ([], 2, {}, bad), "says 0, expected unknown, read 0": ([], None, {"count": 0}, empty), "says nothing, expected 0, read 0": ([], 0, {}, empty)}
    with Sites(shop=ok) as s:
        for number, (name, (titles, expected, facts, outcome)) in enumerate(cases.items()):
            b, c = Bench(tmp, f"p{number}", f"s{number}"), Counting(titles, **facts)
            job = web_job(s.url["shop"] + "/list", expected={"count": expected, "empty_ok": True})
            b.run(job, c)
            t, done = b.records("target")[0], outcome[0] == "ok"
            equal(name, ((t["outcome"], t["reason"]), t["observed"]["count"], t["expected"]["count"], completed(b), b.run(job, c).requests), (outcome, len(titles), expected, int(done), int(not done)))
            if "count" in facts:
                equal("  what it says is kept apart", t["observed"]["reported"], int(facts["count"]))


# ---------------------------------------------------------------- R4

PAGE = '<html lang="{}"><head><title>{}</title>{}</head><body>{}</body></html>'
WIDGET = '<div class="g-recaptcha" data-sitekey="k"></div>'
FRENCH = "<h1>Vérifiez que vous êtes un être humain</h1>"
WHY = "<p>We use this step to keep our shop safe for everybody.</p>"
page = lambda body, title="Boutique", head="", lang="fr": PAGE.format(lang, title, head, body)


@test("R4 #17 a verification page in any language or with an explanation gives no item and no completion")
def _(tmp):
    check_, unclear = ("blocked", "bot_check_interactive", 1), ("not_verifiable", "possible_bot_check", 2)       # ruling 4.3: the same screen twice is enough
    host = "<h1>boutique.example</h1><p>Vérifiez que vous êtes un être humain</p>"
    cases = {"a widget and nothing else, under a French title": (page(WIDGET, "Vérification"), check_), "with a button of its own": (page(f"<form><input type=hidden name=t>{WIDGET}<button>Continuer</button></form>", "Vérification"), check_),
             "with a widget in a frame": (page('<iframe src="https://widget.example/google.com/recaptcha/api2/anchor"></iframe>', "Vérification"), check_),
             "English heading and a paragraph, no widget": (page("<h1>Checking your browser</h1>" + WHY, lang="en"), unclear), "English heading and a paragraph, and a widget": (page("<h1>Verify you are human</h1>" + WHY + WIDGET, lang="en"), unclear),
             "French heading under a title that waits": (page("<h1>Vérification en cours</h1>", "Just a moment..."), unclear), "French paragraph under one, nothing to extract": (page("<p>Vérifiez que vous êtes un être humain</p>", "Just a moment..."), unclear),
             "the name of the host and French words under one": (page(host, "Just a moment..."), unclear), "with a long explanation": (page(host + "<p>" + "Cette étape protège notre site contre les robots et les abus. " * 9 + "</p>", "Just a moment..."), unclear)}
    for number, (name, (body, (outcome, reason, arrivals))) in enumerate(cases.items()):
        with Sites(gate=lambda n, p: Reply(200, body)) as s:
            b = Bench(tmp, f"p{number}", f"s{number}", per_group=1)
            job = web_job([f"{s.url['gate']}/{i}" for i in range(6)])
            r = b.run(job)
            t = [x for x in b.records("target") if x["outcome"]]
            equal(name, (s.count("gate"), r.outcomes, {x["reason"] for x in t}, len(b.everything("item")), b.storage.ledger.item_count(b.storage.ledger.run(r.run)["job"]), completed(b)), (arrivals, {outcome: arrivals}, {reason}, 0, 0, 0))
            check("  the record says what was seen", t[0]["evidence"].get("signal"), t[0]["evidence"])
            equal("  only a check holds the site", (len(b.state.checks()), b.group(s, "gate").dropped), (1, True) if outcome == "blocked" else (0, False))
            if outcome != "blocked":
                s.clear()
                b.run(job)
                equal("  the pages are not finished: requests of the next run", s.count("gate"), 1)


@test("R4 #6 #17 such a page proves nothing: not that the site is open again, and not that the page is gone")
def _(tmp):
    waits, screen = page("<p>Checking your browser</p>", "Just a moment...", lang="en"), page(FRENCH + WIDGET)
    turn = [waits]
    with Sites(gate=lambda n, p: Reply(200, turn[0]) if turn[0] else ok(n, p)) as s:
        clock = FakeClock()
        b = Bench(tmp, clock=clock, per_group=2)
        job = web_job([f"{s.url['gate']}/{i}" for i in range(4)])
        b.run(job)
        held, turn[0] = b.state.checks()[0], screen
        clock.now += 7201
        s.clear()
        b.run(job)
        g = b.group(s, "gate")
        equal("as the probe after a passive check", ([c.id for c in b.state.checks()], g.dropped, g.needs_probe, s.peak["gate"] <= 2, completed(b)), ([held.id], True, True, True, 0))
        turn[0] = None
        equal("a real page then opens the site", (b.run(job).outcomes, b.state.checks(), b.group(s, "gate").dropped), ({"ok": 4}, [], False))
    for number, (name, body) in enumerate({"a heading under a title that waits": page(FRENCH, "Just a moment..."), "a text under one": page("<p>Vérification</p>", "Just a moment...")}.items()):
        with Sites(gone=lambda n, p: Reply(404, body)) as s:
            b = Bench(tmp, f"p{number}", f"s{number}")
            job = web_job(s.url["gone"] + "/a")
            equal(f"404 with {name}", (b.run(job).outcomes, b.records("target")[0]["reason"], completed(b), b.run(job).requests), ({"not_verifiable": 1}, "possible_bot_check", 0, 1))
    with Sites(gone=lambda n, p: Reply(404, page("<h1>Page introuvable</h1>"))) as s:
        equal("an ordinary 404 is still an absence", Bench(tmp, "q", "qs").run(web_job(s.url["gone"] + "/a")).outcomes, {"absent": 1})

    class Listing(FixtureWeb):
        def parse(self, job, target, answer):
            yield Evidence({"list_found": True})
    with Sites(shop=lambda n, p: Reply(200, page("<h1>Vérification en cours</h1>", "Just a moment..."))) as s:
        b = Bench(tmp, "r", "rs")
        equal("no verified empty list either", (b.run(web_job(s.url["shop"] + "/l", expected={"empty_ok": True}), Listing()).outcomes, completed(b)), ({"not_verifiable": 1}, 0))

    class Half(FixtureWeb):
        def parse(self, job, target, answer):
            yield from super().parse(job, target, answer)
            raise RuntimeError("broken")
    with Sites(shop=lambda n, p: Reply(200, page(FRENCH, "Just a moment..."))) as s:
        b = Bench(tmp, "h", "hs")
        b.run(web_job(s.url["shop"] + "/a"), Half())
        equal("a parser that breaks half way leaves no item of it", (b.records("target")[0]["reason"], b.records("item")), ("callback_error", []))


@test("R4 #17 ordinary pages beside them")
def _(tmp):
    story = " ".join(f"Phrase numéro {i} sur les robots et les sites." for i in range(20))
    data = '<script type="application/ld+json">{"@context": "https://metadata.example", "@type": "Product", "name": "x"}</script>'
    good = {"a localized heading": page("<h1>Chaussures de course</h1><p>Légères.</p>"), "a localized article": page("<article><h1>Pourquoi les sites vérifient</h1><p>Un texte court.</p></article>"),
            "a contact form": page(f"<h1>Contactez-nous</h1><form><input name=mail><textarea></textarea>{WIDGET}</form>"),
            "fields without a form around them": page(f'<h1>Contactez-nous</h1><div><input type="email"><textarea></textarea>{WIDGET}</div>'),
            "a widget in the footer": page(f"<h1>Chaussures</h1><footer>{WIDGET}</footer>")}
    for number, (name, body) in enumerate(good.items()):
        with Sites(shop=lambda n, p: Reply(200, body)) as s:
            b = Bench(tmp, f"p{number}", f"s{number}")
            job = web_job([f"{s.url['shop']}/{i}" for i in range(2)])
            equal(name, (b.run(job).outcomes, b.run(job).requests, b.state.checks()), ({"ok": 2}, 0, []))
    fields = {"fields": {"title": "h1::text", "note": ".note::text"}, "expected": {"fields": ["title"]}}
    beside = {"an article about checks that shows a widget": page(f"<article><h1>Comment marche reCAPTCHA</h1><p>{story}</p>{WIDGET}</article>"), "a product with a loose widget": page("<h1>Chaussures</h1>" + WIDGET, head=data),
              "a film with an awkward name, marked as one": page("<h1>Are You Human?</h1><p class=note>Cuir</p>", head=data.replace("Product", "Movie"), lang="en")}
    for number, (name, body) in enumerate(beside.items()):
        with Sites(shop=lambda n, p: Reply(200, body)) as s:
            b = Bench(tmp, f"w{number}", f"x{number}")
            equal(name, (b.run(web_job(s.url["shop"] + "/a", **fields)).outcomes, b.records("target")[0]["reason"], b.state.checks()), ({"ok": 1}, None, []))
    rows = '<ul id="list"><li data-id="1" data-title="Are you human?"></li><li data-id="2" data-title="Chaussures"></li></ul>'
    lost = {"a list with an awkward entry": (page(rows, lang="en"), {"rows": True}, {"ok": 1}, None), "a long page that lost its heading and has a loose widget": (page(f"<h2>Chaussures</h2><p>{story}</p>{WIDGET}"), {}, {"not_verifiable": 1}, "missing_field"),
            "a product that lost its heading": (page("<h2>Chaussures</h2>" + WIDGET, head=data), {}, {"not_verifiable": 1}, "missing_field")}
    for number, (name, (body, options, outcomes, reason)) in enumerate(lost.items()):
        with Sites(shop=lambda n, p: Reply(200, body)) as s:
            b = Bench(tmp, f"q{number}", f"t{number}")
            equal(name, (b.run(web_job(s.url["shop"] + "/a", **options)).outcomes, b.records("target")[0]["reason"]), (outcomes, reason))


# ---------------------------------------------------------------- R5

@test("R5 #18 a connector that fails during the one request of a correction")
def _(tmp):
    def broken(place):
        class Broken(FixtureWeb):
            def fetch(self, *args):
                answer = super().fetch(*args)
                if place == "fetch":
                    raise RuntimeError(f"broken with {MARK}")
                return answer

            def parse(self, *args):
                if place == "parse":
                    raise RuntimeError("broken")
                return super().parse(*args)

            def signal(self, *args):
                if place == "signal":
                    raise RuntimeError("broken")
                return super().signal(*args)

            def content_type(self, answer):
                if place == "content_type":
                    raise RuntimeError("broken")
                return super().content_type(answer)
        return Broken({"site": MARK})
    asks = Reply(200, page('<p>Verify you are human</p>' + WIDGET, "Verify", lang="en"))
    for number, place in enumerate(("fetch", "parse", "signal", "content_type")):
        up = [True]
        with Sites(gate=lambda n, p: asks if up[0] else ok(n, p)) as s:
            b, state = Bench(tmp, f"p{number}", f"s{number}", per_group=1), f"s{number}"
            job = web_job([f"{s.url['gate']}/{i}" for i in range(3)])
            b.run(job)
            c = b.state.checks()[0]
            cli(tmp, "bot-check", "correct", s.url["gate"][7:], str(c.id), typed="a shop\nseen\nyes\n", state=state)
            up[0] = False
            s.clear()
            try:
                b.run(job, broken(place))
            except RuntimeError as exc:
                check("nothing escapes", False, exc)
                continue
            t, f = [x for x in b.records("target") if x["key"] == c.target][-1], b.state.corrections()[0]
            equal(f"{place}: one send, and how it ended", (s.count("gate"), t["outcome"], t["reason"], f.state, f.result), (1, "failed", "callback_error", "finished", "failed/callback_error"))
            again = b.run(job).requests, b.run(job, resume=b.last.run).requests
            equal("  no replay, and the site stays held", (s.count("gate"), again[0], b.state.checks()[0].id), (1, 0, c.id))
            check("  the operator can see it", "failed/callback_error" in cli(tmp, "bot-check", "list", state=state)[1])
            equal("  without the secret", [f for f in FORMS if f in on_disk(tmp / f"p{number}", tmp / state)], [])


@test("R4 #18 a correction that is answered by such a page")
def _(tmp):
    body = [page('<p>Verify you are human</p>' + WIDGET, "Verify", lang="en")]
    with Sites(gate=lambda n, p: Reply(200, body[0])) as s:
        b = Bench(tmp, "p", "ps", per_group=1)
        job = web_job([f"{s.url['gate']}/{i}" for i in range(3)])
        b.run(job)
        c = b.state.checks()[0]
        cli(tmp, "bot-check", "correct", s.url["gate"][7:], str(c.id), typed="a shop\nseen\nyes\n", state="ps")
        body[0] = page(FRENCH + WIDGET)
        s.clear()
        b.run(job), b.run(job)
        equal("one send, no item, and the site stays held", (s.count("gate"), b.state.corrections()[0].result, b.everything("item"), b.state.checks()[0].id, b.group(s, "gate").dropped),
              (1, "not_verifiable/possible_bot_check", [], c.id, True))


@test("R5 #25 a connector that cannot read an answer still obeys it")
def _(tmp):
    class Broken(FixtureWeb):
        def signal(self, answer):
            raise RuntimeError("broken")
    for number, (name, reply, outcome) in enumerate((("content", Reply(body=detail("x")), ("failed", "callback_error")), ("a rate limit", Reply(429, headers={"Retry-After": "3000"}), ("blocked", "rate_limited")),
                                                     ("a refusal", Reply(403, detail("no")), ("blocked", "refused")), ("a check", Reply(200, page(WIDGET)), ("blocked", "bot_check_interactive")))):
        with Sites(shop=lambda n, p: reply) as s:
            b = Bench(tmp, f"p{number}", f"s{number}", clock=FakeClock(), per_group=1)
            b.run(web_job(s.url["shop"] + "/a"), Broken())
            t = b.records("target")[0]
            equal(name, ((t["outcome"], t["reason"]), s.count("shop"), completed(b)), (outcome, 1, 0))


main()
