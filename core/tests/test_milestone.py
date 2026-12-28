"""Page classification and policy recovery."""

import json
import os

from harness import check, equal, main, test
from bench import Bench, FakeClock, child, cli, default_connector, finished, killed, star, web_job
from fake_sites import Reply, Sites, detail, listing
from fixture_connectors import FixtureSearch, FixtureWeb, OtherEngine
from gunsmith_core import runner
from gunsmith_core.connector import Evidence, Item, Target
from gunsmith_core.job import Grant
from gunsmith_core.keys import LimitGroup, Scope
from gunsmith_core.optout import OptOut
from gunsmith_core.outcomes import Signal
from gunsmith_core.policy import Policy, Tuning

ok = lambda n, path: Reply(body=detail("T " + path))
pages = lambda sites, name, n, start=0: [f"{sites.url[name]}/{i}" for i in range(start, start + n)]
page = lambda body, title="Shop": f"<html><head><title>{title}</title></head><body>{body}</body></html>"
W = '<div class="g-recaptcha" data-sitekey="k"></div>'
gated = lambda label, more="": f"<form action=/x method=post><input type=hidden name=f value=1>{more}{W}<button>{label}</button></form>"
ROBOTS = {"robots_txt_obey": True, "robots_parser": star}


def state_of(b, sites, name="shop") -> tuple:
    g = b.group(sites, name)
    return g.strikes, g.policy_strikes, g.block_streak, g.needs_probe, g.dropped


# ---------------------------------------------------------------- V08

def judged(tmp, name, body, n=4, options=None):
    """(arrivals, outcomes, reasons, items, questions, held until, screens that look alike) of n pages that all look like this."""
    with Sites(shop=lambda _, p: Reply(body=body)) as s:
        b = Bench(tmp, name, name + "s", per_group=1)
        r = b.run(web_job(pages(s, "shop", n), **(options or {})))
        reasons = {t["reason"] for t in b.records("target") if t["outcome"]}
        done = b.storage.ledger._one("SELECT COALESCE(SUM(completed), 0) FROM targets")[0]
        return s.count("shop"), r.outcomes, reasons, len(b.records("item")), done, b.state.checks(), b.group(s, "shop").until, [x.pages for x in b.state.suspects()]


CONTENT = (4, {"ok": 4}, {None}, 4, 4, [], 0.0, [])
LOST = (4, {"not_verifiable": 4}, {"missing_field"}, 0, 0, [], 0.0, [])
UNCLEAR = (2, {"not_verifiable": 2}, {"possible_bot_check"}, 0, 0, [], 0.0, [2])


@test("#17 V08 case 1: a title alone does not disqualify a page that describes something")
def _(tmp):
    shirt = "<h1>Robot T-shirt</h1><p>Soft cotton in blue and green.</p>"
    cases = {"Are you a robot?": page(shirt, "Are you a robot?"), "Just a moment...": page(shirt, "Just a moment..."), "Verify you are human": page(shirt, "Verify you are human"),
             "in a list": page("<h1>Robot T-shirt</h1><ul><li>Cotton</li><li>Blue or green</li></ul>", "Are you a robot?"),
             "that names robots itself": page("<h1>Robot T-shirt</h1><p>A robot printed on heavy cotton.</p>", "Are you a robot?"),
             "German": page("<h1>Roboter-T-Shirt</h1><p>Weiche Baumwolle in Blau und Grün.</p>", "Are you a robot?"), "French": page("<h1>T-shirt robot</h1><p>Coton doux, bleu et vert.</p>", "Are you a robot?"),
             "Korean": page("<h1>로봇 티셔츠</h1><p>부드러운 면, 파란색과 초록색.</p>", "Are you a robot?"), "Japanese": page("<h1>ロボットTシャツ</h1><p>柔らかい綿、青と緑。</p>", "Are you a robot?")}
    for number, (name, body) in enumerate(cases.items()):
        equal(name, judged(tmp, f"p{number}", body), CONTENT)
    beside = {"a single word": "<h1>Robot T-shirt</h1><p>Cotton.</p>", "a greeting": "<h1>Robot T-shirt</h1><p>Welcome to our website.</p>", "a heading that greets": "<h1>Welcome</h1><p>Soft cotton in blue and green.</p>",
              "more about the visit than about anything else": "<h1>Studio Kim</h1><p>Unusual activity was detected from your network and access was blocked until further notice by support staff.</p>"}
    for number, (name, body) in enumerate(beside.items()):          # nothing but the title speaks against these, and words are not weighed
        equal(name, judged(tmp, f"r{number}", page(body, "Are you a robot?")), CONTENT)
    lost = page("<h2>Robot T-shirt</h2><p>Soft cotton in blue and green.</p>", "Are you a robot?")
    equal("the same page without its h1 is a missing field", judged(tmp, "lost", lost), LOST)
    bare = {"no description": "<h1>Robot T-shirt</h1>",
            "a heading that only waits": "<h1>Checking your browser</h1><p>Soft cotton in blue and green.</p>", "a heading that asks below one that does not": "<h1>Robot T-shirt</h1><h2>Verify you are human</h2><p>Soft cotton in blue and green.</p>"}
    for number, (name, body) in enumerate(bare.items()):
        equal(f"{name}: unclear", judged(tmp, f"q{number}", page(body, "Are you a robot?")), UNCLEAR)


@test("#17 V08: a page that verification replaces is still a check, and stops the site at once")
def _(tmp):
    screens = {"a widget and nothing else": W, "with a button": f"<form>{W}<button>Enter</button></form>", "asked, and a button of its own": "<h1>Verify you are human</h1>" + gated("Let me in"),
               "asked, above a download": "<h1>Verify you are human</h1>" + gated("Download")}
    for number, (name, body) in enumerate(screens.items()):
        seen = judged(tmp, f"p{number}", page(body))
        equal(name, (seen[:5], [c.kind for c in seen[5]], seen[7]), ((1, {"blocked": 1}, {"bot_check_interactive"}, 0, 0), ["interactive"], []))
    with Sites(shop=lambda n, p: Reply(body=page("<h1>Blue vase</h1><p>Hand-thrown stoneware with a matte glaze.</p>"), headers={"cf-mitigated": "challenge"})) as s:
        b = Bench(tmp, "h", "hs", per_group=1)
        r = b.run(web_job(pages(s, "shop", 3)))
        equal("the header made for it wins over a page that describes something", (s.count("shop"), r.outcomes, b.records("item"), len(b.state.checks())), (1, {"blocked": 1}, [], 1))


SCREENS = {"Finnish": ("Vahvista, että olet ihminen", "Tämä vaihe suojaa sivustoamme."), "French": ("Vérifiez que vous êtes un être humain", "Cette étape protège notre site contre les robots."),
           "Turkish": ("İnsan olduğunuzu doğrulayın", "Bu adım sitemizi korur."), "Japanese": ("あなたが人間であることを確認してください", "この手順は当サイトを保護します。"),
           "Greek": ("Επιβεβαιώστε ότι είστε άνθρωπος", "Αυτό το βήμα προστατεύει τον ιστότοπό μας."), "Indonesian": ("Verifikasi bahwa Anda manusia", "Langkah ini melindungi situs kami dari robot.")}


@test("#17 #18 V08 ruling 4.3: verification screens in languages that the phrases do not cover")
def _(tmp):
    for number, (name, (heading, reason)) in enumerate(SCREENS.items()):
        shapes = {"nothing but the heading": f"<h1>{heading}</h1>", "nothing but a text": f"<p>{heading}</p>", "under the name of the host, with a reason": f"<h1>shop.example.com</h1><p>{heading}</p><p>{reason}</p>"}
        for i, (shape, body) in enumerate(shapes.items()):
            equal(f"{name}, under a title that waits: {shape}", judged(tmp, f"p{number}{i}", page(body, "Just a moment...")), UNCLEAR)
        # Only its words tell this screen from a shirt under the same title, and nothing is made of them.
        equal(f"{name}, a heading and a reason", judged(tmp, f"t{number}", page(f"<h1>{heading}</h1><p>{reason}</p>", "Just a moment...")), CONTENT)
    broad = page(f"<h1>{SCREENS['French'][0]}</h1>", "Just a moment...")

    class Broad(FixtureWeb):
        def parse(self, job, target, answer):
            yield Item({"title": " ".join(SCREENS["French"][:2])})
    with Sites(shop=lambda n, p: Reply(body=broad)) as s:
        b = Bench(tmp, "broad", "broads", per_group=1)
        more = ({"connector": Broad()}, {}) if os.environ.get("GUNSMITH_TEST_ENGINE") != "scrapling" else ({}, {"fields": {"title": "body"}})
        r = b.run(web_job(pages(s, "shop", 4), **more[1]), **more[0])
        equal("a selector that catches everything", (s.count("shop"), r.outcomes, b.records("item"), b.state.checks()), (2, {"not_verifiable": 2}, [], []))
    ordinary = {"a shop in Finnish": "<h1>Sininen maljakko</h1><p>Käsin dreijattua kivitavaraa.</p>", "in Greek": "<h1>Μπλε βάζο</h1><p>Χειροποίητο κεραμικό.</p>"}
    for number, (name, body) in enumerate(ordinary.items()):
        equal(name, judged(tmp, f"o{number}", page(body)), CONTENT)


@test("#17 V08: that a selector found something does not change what the page is")
def _(tmp):
    bodies = [page("<h1>Vérifiez</h1>", "Just a moment..."), page("<h1>Verify you are human</h1><p>We use this step to keep our shop safe.</p>"), page("<p>Verify you are human</p>" + W), page(W), page(W, "Are you a robot?")]
    catch = {"the heading": {"title": "h1::text"}, "everything": {"title": "body"}, "nothing": {"title": ".none::text"}}
    said = [[judged(tmp, f"p{number}{i}", body, n=1, options={"fields": fields})[1:4] for i, fields in enumerate(catch.values())] for number, body in enumerate(bodies)]
    equal("one answer for each page", {len(set(map(str, x))) for x in said}, {1})
    equal("  and which", [next(iter(x[0][1])) for x in said], ["possible_bot_check"] * 2 + ["bot_check_interactive"] * 3)


# ---------------------------------------------------------------- Q2

def odd(kind):
    """The connector under test, with one fault in what it reads from /odd..."""
    base = type(default_connector())

    class Odd(base):
        def parse(self, job, target, answer):
            if "/odd" not in answer.url or kind == "none":
                yield from super().parse(job, target, answer)
            elif kind == "count":
                yield Evidence({"list_found": True, "count": 3})
            elif kind == "empty":
                yield Evidence({"list_found": True})
            else:
                if kind == "partial":
                    yield from super().parse(job, target, answer)
                raise RuntimeError("synthetic")
    return Odd()


UNSURE = page("<h1>Vérifiez</h1>", "Just a moment...")
FRENCH = page("<h1>Vérifiez que vous êtes un être humain</h1>" + W, "Boutique")      # the screen of R4, word for word. On a site with nothing on record it is read like any page
NUMBERED = '<html><head><title>Boutique</title></head><body><h1>Vérifiez que vous êtes un être humain</h1><div class="g-recaptcha"></div><p>Référence 7f{}a9, {}</p></body></html>'.format(1, "10.0.0.1")      # the one of ruling 4.3, the same
BESIDE = page("<h1>Blue vase</h1><p>Stoneware with a matte glaze.</p>" + W)            # a widget beside content
# name -> (the answer, the fault in the connector, outcome, reason)
NEUTRAL = {"a blank page": (Reply(body=""), "none", "not_verifiable", "empty_result"), "an error in JSON": (Reply(body='{"error": "x"}', headers={"Content-Type": "application/json"}), "none", "not_verifiable", "unexpected_content_type"),
           "a missing field": (Reply(body=detail(None)), "none", "not_verifiable", "missing_field"), "an item, then a fault": (Reply(body=detail("x")), "partial", "failed", "callback_error"),
           "a wrong count": (Reply(body=listing([])), "count", "not_verifiable", "count_mismatch"), "a fault": (Reply(body=detail("x")), "fault", "failed", "callback_error"),
           "a page that may be a check": (Reply(body=UNSURE), "none", "not_verifiable", "possible_bot_check"),
           "a request that explains itself": (Reply(body=page("<h1>Verify you are human</h1><p>We use this step to keep our shop safe.</p>")), "none", "not_verifiable", "possible_bot_check"),
           "a heading in unknown words and a widget": (Reply(body=FRENCH), "none", "not_verifiable", "possible_bot_check"),
           "the same with a request number and an address": (Reply(body=NUMBERED), "none", "not_verifiable", "possible_bot_check"), "404": (Reply(404), "none", "absent", "not_found"), "400": (Reply(400), "none", "failed", "client_error"),
           "a redirect out of the scope": (Reply(302, headers={"Location": "http://127.0.0.1:9/x"}), "none", "not_verifiable", "redirect_out_of_scope")}
GOOD = {"the page": (Reply(body=detail("x")), "none", "ok", None), "a widget beside the content": (Reply(body=BESIDE), "none", "ok", None),
        "a widget beside content in numbers": (Reply(body=page("<h1>Blue vase</h1><p>Nr. 7f1a9, 30 cm, 45.00 EUR</p>" + W)), "none", "ok", None), "a verified empty list": (Reply(body=listing([])), "empty", "ok", "verified_empty")}


def job_of(sites, paths, **more):
    return web_job([sites.url["shop"] + p for p in paths], expected={"empty_ok": True}, **more)


@test("#4 #5 #25 Q2: four refusals, one other answer, one refusal")
def _(tmp):
    for number, (name, (reply, fault, outcome, reason)) in enumerate((NEUTRAL | GOOD).items()):
        with Sites(shop=lambda n, p: reply if p == "/odd" else Reply(403)) as s:
            b = Bench(tmp, f"p{number}", f"s{number}", per_group=1)
            r = b.run(job_of(s, ["/0", "/1", "/2", "/3", "/odd", "/4", "/5"]), odd(fault))
            t = next(t for t in b.records("target") if t["source"]["url"].endswith("/odd") or t["source"].get("requested", "").endswith("/odd"))
            good = name in GOOD
            equal(f"{name}: arrivals, streak, dropped, waiting", (s.count("shop"), b.group(s, "shop").block_streak, b.group(s, "shop").dropped, r.pending), (7, 2, False, 0) if good else (6, 5, True, 1))
            equal("  under its own name, charged once", (t["outcome"], t["reason"], r.requests, r.pages), (outcome, reason, s.count("shop"), s.count("shop")))


@test("#1 #2 #24 Q2: after a rate rest the pages go one at a time until one is good")
def _(tmp):
    for number, (name, (reply, fault, outcome, reason)) in enumerate(NEUTRAL.items()):
        turn = {"rest": True}

        def shop(n, p):
            if turn.pop("rest", None):
                return Reply(429, headers={"Retry-After": "10"})
            reply_ = reply if "/odd" in p else ok(n, p)
            return Reply(reply_.status, reply_.body, reply_.headers, 0.02, reply_.drop)
        with Sites(shop=shop) as s:
            clock = FakeClock()
            b = Bench(tmp, f"p{number}", f"s{number}", clock=clock, max_wait=0.0)
            b.run(job_of(s, ["/odd1"]), odd(fault), tuning=Tuning(delay=0.0, per_group=1, max_wait=0.0))
            clock.now += 11
            s.clear(), s.peak.clear()
            r = b.run(job_of(s, ["/odd1", "/odd2", "/odd3"]), odd(fault))
            # The three odd targets went out alone, and the strike is still there.
            equal(f"{name}: arrivals, most at once, results", (s.count("shop"), s.peak["shop"], r.outcomes), (3, 1, {outcome: 3}) if reason != "possible_bot_check" else (2, 1, {outcome: 2}))
            equal("  strikes, probe", state_of(b, s), (1, 0, 0, True, False))
            r = b.run(job_of(s, ["/0", "/1", "/2", "/3"], job="good"), odd(fault))
            equal("  one good page ends it", (r.outcomes, state_of(b, s)), ({"ok": 4}, (0, 0, 0, False, False)))
    answers = iter((429, 200, 429, 200, 429))
    with Sites(shop=lambda n, p: Reply(next(answers), headers={"Retry-After": "10"})) as s:
        b = Bench(tmp, "z", "zs", clock=FakeClock(), per_group=1)
        r = b.run(web_job(pages(s, "shop", 6)))
        equal("blank pages between them do not save it from the third rest", (s.count("shop"), state_of(b, s), r.outcomes, r.pending), (5, (3, 0, 0, True, True), {"blocked": 3, "not_verifiable": 2}, 1))


WAITS = Reply(body=page("<p>Checking your browser</p>", "Just a moment..."))


def looked(tmp, name, reply, fault):
    """A site that showed a passive check, was left alone for its rest, and is then looked at once."""
    turn = {"check": True}

    def shop(n, p):
        if turn["check"]:
            return WAITS
        return reply if "/odd" in p else ok(n, p)
    s = Sites(shop=shop, free=ok)
    clock = FakeClock()
    b = Bench(tmp, name, name + "s", clock=clock)
    job = job_of(s, ["/odd"])
    b.run(job, odd(fault))
    held = b.state.checks()[0]
    clock.now += 7201
    turn["check"] = False
    s.clear()
    return s, b, job_of(s, ["/odd", "/0", "/1", "/2"]), held


@test("#17 Q2: one look at a site with a passive check, and only the content closes it")
def _(tmp):
    more = {"500": (Reply(500), "none", "failed", "server_error"), "no answer": (Reply(drop=True), "none", "failed", "connection")}
    for number, (name, (reply, fault, outcome, reason)) in enumerate((NEUTRAL | more).items()):
        s, b, job, held = looked(tmp, f"p{number}", reply, fault)
        with s:
            job = job | {"seeds": job["seeds"] + pages(s, "free", 2), "scope": job["scope"] + [s.url["free"] + "/"]}
            r = b.run(job, odd(fault))
            t = next(t for t in b.records("target") if t["outcome"] and s.url["shop"] in json.dumps(t["source"]))
            equal(f"{name}: one arrival, no second try, the others wait", (s.count("shop"), t["outcome"], t["reason"], r.pending, {x["reason"] for x in b.records("target") if not x["outcome"]}), (1, outcome, reason, 3, {"bot_check_passive"}))
            equal("  the check stays open, other sites go on", ([(c.id, c.kind) for c in b.state.checks()], b.group(s, "shop").needs_probe, s.count("free")), ([(held.id, "passive")], True, 2))
            equal("  the same run, resumed, looks no more, on another engine neither", (b.run(job, odd(fault), resume=r.run).requests, b.run(job, OtherEngine(), resume=r.run).requests, s.count("shop")), (r.requests, r.requests, 1))
            r = b.run(job, odd(fault))
            equal("  the next run looks at another page, and that opens the site", (s.paths("shop")[1], sorted(s.paths("shop"))[:3], b.state.checks(), state_of(b, s)), ("/0", ["/0", "/1", "/2"], [], (0, 0, 0, False, False)))


@test("#1 #4 #17 Q2: a widget and nothing that names the page: read as ever where nothing stands, no recovery where something does")
def _(tmp):
    for number, body in enumerate((FRENCH, NUMBERED)):
        with Sites(shop=lambda n, p: Reply(body=body)) as s:
            b = Bench(tmp, f"o{number}", f"os{number}", per_group=1)
            r = b.run(web_job(pages(s, "shop", 4)))
            equal("nothing stands: arrivals, results, items, state", (s.count("shop"), r.outcomes, len(b.records("item")), state_of(b, s), b.state.checks()), (4, {"ok": 4}, 4, (0, 0, 0, False, False), []))
    more = '<article><a href="/w/1">Aide</a> <a href="/w/2">Contact</a></article>'
    first = {"a refusal": Reply(403), "a rate rest": Reply(429, headers={"Retry-After": "10"}), "a passive check": WAITS}
    stands = {"a refusal": (0, 0, 1, False, False), "a rate rest": (1, 0, 0, True, False), "a passive check": (0, 0, 0, True, True)}
    for number, (name, reply) in enumerate(first.items()):
        turn = [reply]
        with Sites(shop=lambda n, p: turn[0]) as s:
            b = Bench(tmp, f"p{number}", f"s{number}", clock=FakeClock(), per_group=1, max_wait=0.0)
            job = web_job(pages(s, "shop", 1))
            shown = {"the screen": (FRENCH, job), "with links that a list follows": (FRENCH.replace("</body>", more + "</body>"), web_job(pages(s, "shop", 1), job="list", detail_links="article a[href]")),
                     "with the widget in a footer": (FRENCH.replace(W, f"<footer>{W}</footer>"), job), "with a request number and an address": (NUMBERED, job)}
            b.run(job)
            b.clock.now += 7201
            equal(f"{name} stands", state_of(b, s), stands[name])
            for what, (body, asked) in shown.items():
                turn[0], before = Reply(body=body), s.count("shop")
                r = b.run(asked)
                done = b.storage.ledger._one("SELECT COALESCE(SUM(completed), 0) FROM targets")[0]
                equal(f"  {what}: one arrival, in doubt, no item, no child, not finished, and it still stands", (s.count("shop") - before, [(t["outcome"], t["reason"]) for t in b.records("target")], b.records("item"), b.storage.ledger._one("SELECT COUNT(*) FROM children")[0], done, state_of(b, s), len(b.state.checks())),
                      (1, [("not_verifiable", "possible_bot_check")], [], 0, 0, stands[name], int(name == "a passive check")))
            turn[0] = Reply(body=BESIDE)
            r = b.run(web_job(pages(s, "shop", 3, 5)))
            equal("  content ends it, with a widget beside it too, and the page that was left is fetched with the three", (r.outcomes, state_of(b, s), b.state.checks()), ({"ok": 4}, (0, 0, 0, False, False), []))
            turn[0] = Reply(body=FRENCH)
            equal("  and then the screen is read as ever", b.run(web_job(pages(s, "shop", 2, 8))).outcomes, {"ok": 2})


@test("#7 #17 B06: a look that was cut off is used up")
def _(tmp):
    for number, kills in enumerate((1, 2)):
        up = [True]
        with Sites(shop=lambda n, p: WAITS if up[0] else ok(n, p)) as s:
            name, job = f"p{number}", web_job(pages(s, "shop", 3))
            b = Bench(tmp, name, name + "s", per_group=1)
            run = b.run(job).run
            held = b.state.checks()[0]
            b.state._db.execute("UPDATE groups SET check_until=0")          # its rest is over
            up[0] = False
            s.clear()
            again = lambda: child(tmp, job, name, name + "s", kill="sent:1", resume=run, tuning={"per_group": 1})
            check("killed after the send", killed(again()))
            if kills == 2:
                equal("the same run in another process sends nothing, so nothing ends it", (finished(again())["pending"], s.count("shop")), (2, 1))
            r = b.run(job, resume=run)
            equal(f"resumed once more after {kills}: arrivals, waiting, why, the check", (s.count("shop"), r.pending, {x["reason"] for x in r.sites.values()}, [c.id for c in b.state.checks()]), (1, 2, {"bot_check_passive"}, [held.id]))
            equal("a new run has a look of its own", (b.run(job).outcomes, s.count("shop"), b.state.checks()), ({"ok": 3}, 4, []))
    up = [True]
    with Sites(shop=lambda n, p: WAITS if up[0] else Reply(404) if p == "/robots.txt" else ok(n, p)) as s:
        b, job = Bench(tmp, "r", "rs", per_group=1), web_job(pages(s, "shop", 3))
        run = b.run(job, **ROBOTS).run
        b.state._db.execute("UPDATE groups SET check_until=0")
        b.state._db.execute("UPDATE checks SET about='page'")
        up[0] = False
        s.clear()

        class Cut(Exception):
            pass
        real = runner.Run.handle

        def handle(self, work, *args):
            if work.lookup:
                raise Cut
            return real(self, work, *args)
        runner.Run.handle = handle
        try:
            b.run(job, resume=run, robots_parser=star)
        except Cut:
            pass
        finally:
            runner.Run.handle = real
        r = b.run(job, resume=run, robots_parser=star)
        equal("cut off at the lookup, the run still has its look", (s.paths("shop"), r.outcomes, b.state.checks()), (["/robots.txt", "/robots.txt", "/0", "/1", "/2"], {"ok": 3}, []))
    turn = [WAITS]
    with Sites(shop=lambda n, p: turn[0] or ok(n, p)) as s:                # the look finds a question, and the operator corrects it
        clock = FakeClock()
        b = Bench(tmp, "z", "zs", per_group=1, clock=clock)
        job = web_job(pages(s, "shop", 3))
        run = b.run(job).run
        clock.now += 7201
        turn[0] = Reply(body=page("<p>Please verify you are human</p>" + W, "Verify"))
        b.run(job, resume=run)
        c = b.state.checks()[0]
        s.clear()
        turn[0] = None
        equal("a correction is another matter than a look", (c.kind, cli(tmp, "bot-check", "correct", s.url["shop"][7:], str(c.id), typed="a shop\nseen\nyes\n", state="zs")[0], b.run(job, resume=run).outcomes, s.count("shop"), b.state.checks()),
              ("interactive", 0, {"blocked": 1, "ok": 2}, 2, []))


@test("#13 #17 Q2: the lookup before that look follows the rules for lookups")
def _(tmp):
    s, b, job, held = looked(tmp, "p", Reply(body=""), "none")
    with s:
        shop = lambda n, p: (Reply(500) if n < 3 else Reply(body="User-agent: *\nDisallow: /1\n")) if p == "/robots.txt" else ok(n, p)
        s.add("two", shop)
        site = LimitGroup("site:" + s.url["two"][7:], s.url["two"][7:])
        b.state.open_check(site, "passive", b.clock.now)
        g = b.state.group(site.id)
        g.needs_probe = g.dropped = True
        b.state.save(site, g)
        r = b.run(web_job(pages(s, "two", 3), job="two"), **ROBOTS)
        equal("three tries for the lookup, then one page alone, then the rest", (s.paths("two")[:4], s.count("two"), r.outcomes, b.state.check_for(site.id)), (["/robots.txt"] * 3 + ["/0"], 5, {"ok": 2, "not_verifiable": 1}, None))


@test("#17 #25 Q2: a redirect is no content; the next run goes on where it led")
def _(tmp):
    s, b, job, held = looked(tmp, "p", Reply(302, headers={"Location": "/0"}), "none")
    with s:
        job = job | {"seeds": [s.url["shop"] + "/odd"]}
        r = b.run(job)
        equal("one arrival, and the page waits", (s.paths("shop"), r.outcomes, r.pending, [c.id for c in b.state.checks()]), (["/odd"], {}, 1, [held.id]))
        equal("the same run, resumed", (b.run(job, resume=r.run).pending, s.count("shop")), (1, 1))
        r = b.run(job)
        equal("the next run", (s.paths("shop"), r.outcomes, b.state.checks()), (["/odd", "/0"], {"ok": 1}, []))
    s, b, job, held = looked(tmp, "q", Reply(200), "none")
    with s:                                             # to another site, which nothing holds
        s.add("shop", lambda n, p: Reply(302, headers={"Location": s.url["free"] + "/new"}))
        b.state.open_check(LimitGroup("site:" + s.url["shop"][7:], s.url["shop"][7:]), "passive", b.clock.now)
        g = b.group(s, "shop")
        g.needs_probe = g.dropped = True
        b.state.save(LimitGroup("site:" + s.url["shop"][7:], s.url["shop"][7:]), g)
        r = b.run(web_job(pages(s, "shop", 3), [s.url["shop"] + "/", s.url["free"] + "/"], job="away"))
        equal("a good page elsewhere says nothing about this site", (s.count("shop"), s.count("free"), r.outcomes, r.pending, b.state.check_for("site:" + s.url["shop"][7:]).kind), (1, 1, {"ok": 1}, 2, "passive"))


@test("#2 #3 #4 #17 Q2: a refusal of the look is stronger than the look")
def _(tmp):
    cases = {"403": (Reply(403), ("dropped_blocked",), 1), "429": (Reply(429, headers={"Retry-After": "9000"}), ("dropped_rate_limited",), 1), "the check again": (WAITS, ("dropped_bot_check_passive",), 2)}
    for number, (name, (reply, why, occurrences)) in enumerate(cases.items()):
        s, b, job, held = looked(tmp, f"p{number}", reply, "none")
        with s:
            r = b.run(job)
            g = b.group(s, "shop")
            equal(name, (s.count("shop"), [x["reason"] for x in r.sites.values()], g.dropped, g.until - b.clock.now >= 7200, b.state._db.execute("SELECT COUNT(*) FROM checks").fetchone()[0]), (1, list(why), True, True, occurrences))
            if name == "429":
                equal("  and its deadline is kept", round(g.provider_until - b.clock.now), 9000)


@test("#24 Q2: a good page that was sent before a check or a rest closes neither")
def _(tmp):
    group = LimitGroup("site:x.example", "x.example")
    for number, (signal, more) in enumerate(((Signal.BOT_CHECK, {"kind": "passive"}), (Signal.RATE_LIMITED, {}))):
        b = Bench(tmp, f"p{number}", f"s{number}", clock=FakeClock())
        b.storage.ledger.open_run("r", "j", b.clock.now, {}, {})
        policy = Policy(state=b.state, ledger=b.storage.ledger, run="r", job="j", limits={"requests": 99, "pages": 99, "spend": None}, scope=Scope(["http://x.example/"]), tuning=Tuning(delay=0.0), clock=b.clock)
        early, other = (policy.check(group, "http://x.example/", target=None) for _ in range(2))
        policy.observe(other, signal, **more)
        policy.observe(early, Signal.OK), policy.observe(early, Signal.OK)
        g = b.state.group(group.id)
        equal(signal.value, (len(b.state.checks()), g.strikes, g.needs_probe, policy._flying[group.id]), (1 - number, number, True, 0))
        policy.close()


@test("#14 #23 #25 Q2: an error of the provider inside a 200 is charged once and ends no strike")
def _(tmp):
    JSON = {"Content-Type": "application/json"}
    found = json.dumps({"organic": [{"link": "https://m.example/a", "title": "a"}, {"link": "https://m.example/b", "title": "b"}]})
    with Sites(api=lambda n, p: Reply(body=found if "good" in p else '{"message": "quota"}', headers=JSON)) as s:
        urls = [s.url["api"] + x for x in ("/1", "/2", "/good")]
        job = {"version": 1, "project": "demo", "job": "search", "capability": "web_search", "seeds": urls, "scope": urls, "revisit": "every_run", "limits": {"spend": 5}, "expected": {"fields": ["link", "title"], "count": 2, "empty_ok": True},
               "options": {"query": "q", "country": "gb", "language": "en", "page": 1, "pagination": "none"}}
        b = Bench(tmp, clock=FakeClock())
        group = FixtureSearch().limit_group(None)
        g = b.state.group(group.id)
        g.strikes, g.block_streak, g.needs_probe = 2, 4, True
        b.state.save(group, g)
        r = b.run(job | {"seeds": urls[:2]}, FixtureSearch(), Grant(tuple(urls), spend=5, cost_per_request=1))
        g = b.state.group(group.id)
        equal("two errors", (r.outcomes, r.spent, s.count("api"), g.strikes, g.block_streak, g.needs_probe), ({"not_verifiable": 2}, 2.0, 2, 2, 4, True))
        equal("the books", (b.state.amounts(run=r.run), len(b.state.open_charges())), ({"settled": 2000000, "reserved": 0, "uncertain": 0}, 0))
        r = b.run(job | {"seeds": urls[2:]}, FixtureSearch(), Grant(tuple(urls), spend=5, cost_per_request=1))
        g = b.state.group(group.id)
        equal("one result", (r.outcomes["ok"], g.strikes, g.block_streak, g.needs_probe), (1, 0, 0, False))


@test("#18 Q2: the one look of a correction keeps its own rules")
def _(tmp):
    asks = page('<p>Please verify you are human</p>' + W, "Verify")
    up = [Reply(body=asks)]
    with Sites(shop=lambda n, p: up[0] or ok(n, p)) as s:
        b = Bench(tmp, "p", "ps", per_group=1)
        job = web_job(pages(s, "shop", 3))
        b.run(job)
        c = b.state.checks()[0]
        fix = lambda evidence: cli(tmp, "bot-check", "correct", s.url["shop"][7:], str(c.id), typed=f"a shop\n{evidence}\nyes\n", state="ps")[0]
        s.clear()
        up[0] = Reply(body="")
        fix("one")
        r = b.run(job)
        equal("a blank page: used up, still held", (s.count("shop"), b.state.corrections()[0].result, [x.id for x in b.state.checks()], b.group(s, "shop").dropped, r.pending), (1, "not_verifiable/empty_result", [c.id], True, 2))
        equal("the others wait for the question, not for a look", {x["reason"] for x in b.records("target") if not x["outcome"]}, {"bot_check_interactive"})
        equal("and no second one by itself", (b.run(job).requests, b.run(job, resume=r.run).requests, s.count("shop")), (0, 1, 1))
        up[0] = None
        equal("a new review", (fix("two"), b.run(job).outcomes, b.state.checks(), state_of(b, s)), (0, {"ok": 3}, [], (0, 0, 0, False, False)))


# ---------------------------------------------------------------- robots.txt

@test("#13 #24 policy: only a robots.txt that lets a waiting page through ends its own strikes")
def _(tmp):
    rules = {"denies all": ("User-agent: *\nDisallow: /\n", 0), "denies each page that waits, and no other": ("User-agent: *\nDisallow: /0\nDisallow: /1\nDisallow: /2\n", 0),
             "allows one of three": ("User-agent: *\nDisallow: /0\nDisallow: /1\n", 1), "allows all": ("User-agent: *\nDisallow:\n", 3), "there is none": (None, 3)}
    for number, (name, (text, sent)) in enumerate(rules.items()):
        said = [Reply(429, headers={"Retry-After": "10"})]
        with Sites(shop=lambda n, p: said[0] if p == "/robots.txt" else ok(n, p)) as s:
            clock, stage = FakeClock(), f"p{number}"
            job = web_job(pages(s, "shop", 3))
            b = Bench(tmp, stage, stage + "s", clock=clock, max_wait=0.0)
            run = b.run(job, **ROBOTS).run
            equal(f"{name}: a rest for the lookup", (s.paths("shop"), state_of(b, s), b.last.pending), (["/robots.txt"], (0, 1, 0, True, False), 3))
            b.close()
            clock.now += 11
            said[0] = Reply(404) if text is None else Reply(body=text)
            b = Bench(tmp, stage, stage + "s", clock=clock, max_wait=0.0)
            r = b.run(job, resume=run, robots_parser=star)
            expected = {k: v for k, v in (("not_verifiable", 3 - sent), ("ok", sent)) if v}
            equal("  resumed: one lookup, then what it allows", (s.count("shop", "/robots.txt"), len(s.hits) - 2, r.outcomes, r.requests, r.pages, r.pending), (2, sent, expected, 2 + sent, sent, 0))
            equal("  the strike", state_of(b, s), (0, 0, 0, False, False) if sent else (0, 1, 0, True, False))
            denied = {(t["reason"], t["attempted"]) for t in b.records("target") if t["outcome"] == "not_verifiable"}
            equal("  pages it denies are settled and never sent", denied, {("robots_disallowed", False)} if sent < 3 else set())
            b.close()
            said[0] = Reply(429, headers={"Retry-After": "10"})
            seen = []
            for _ in range(2):                          # the site asks for rest again, over a restart
                b = Bench(tmp, stage, stage + "s", clock=clock, max_wait=0.0)
                b.run(job | {"job": "later"}, **ROBOTS)
                seen.append((b.group(s, "shop").policy_strikes, b.group(s, "shop").dropped))
                b.close()
                clock.now += 11
            equal("  two more rests: is it the third in a row?", seen, [(1, False), (2, False)] if sent else [(2, False), (3, True)])


@test("#13 #24 policy: a target that may not go out makes nobody eligible")
def _(tmp):
    said = [Reply(429, headers={"Retry-After": "10"})]
    with Sites(shop=lambda n, p: said[0] if p == "/robots.txt" else ok(n, p)) as s:
        clock = FakeClock()
        b = Bench(tmp, clock=clock, max_wait=0.0)
        whole = web_job([s.url["shop"] + "/open/1", s.url["shop"] + "/shut/1"])
        b.run(whole, **ROBOTS)
        clock.now += 11
        said[0] = Reply(body="User-agent: *\nDisallow: /shut\n")
        s.clear()
        r = b.run(web_job(s.url["shop"] + "/shut/1", [s.url["shop"] + "/shut"]), **ROBOTS)
        equal("the page it allows is outside today's scope", (s.paths("shop"), state_of(b, s), r.outcomes, r.pending), (["/robots.txt"], (0, 1, 0, True, False), {"not_verifiable": 1}, 1))
        r = b.run(whole, **ROBOTS)
        equal("inside it, it counts", (s.paths("shop")[1:], state_of(b, s)), (["/robots.txt", "/open/1"], (0, 0, 0, False, False)))


@test("#13 #17 #24 policy: what pages caused is not for robots.txt to clear")
def _(tmp):
    turn = [None]
    with Sites(shop=lambda n, p: turn[0] if turn[0] and p != "/robots.txt" else Reply(body="User-agent: *\nDisallow: /0\n") if p == "/robots.txt" else ok(n, p)) as s:
        clock = FakeClock()
        b = Bench(tmp, clock=clock, max_wait=0.0, per_group=1)
        job = web_job(pages(s, "shop", 3))
        turn[0] = WAITS
        b.run(job, **ROBOTS)
        g = b.group(s, "shop")
        g.block_streak, g.strikes, g.policy_strikes = 3, 1, 1
        b.state.save(LimitGroup("site:" + s.url["shop"][7:], s.url["shop"][7:]), g)
        clock.now += 7201
        turn[0] = Reply(body="")
        s.clear()
        r = b.run(job, **ROBOTS)
        equal("the lookup allows, the page after it is blank", (s.paths("shop"), state_of(b, s), len(b.state.checks())), (["/robots.txt", "/1"], (1, 0, 3, True, True), 1))
        turn[0] = None
        b.run(job, **ROBOTS)
        equal("a good page clears it all", (state_of(b, s), b.state.checks()), ((0, 0, 0, False, False), []))


# ---------------------------------------------------------------- Q3

def after_strike(tmp, name, paths, rules, *, aside=False, limits=None, first="other", optout=None, connector=None, resume=False, before=None):
    """The lookup of `shop` was refused once. Then a run whose only page slot goes to another site. `aside`: its
    pages were put aside for the page limit before the lookup is answered. Returns what arrived and what is left."""
    said = [Reply(429, headers={"Retry-After": "10"})]
    with Sites(shop=lambda n, p: said[0] if p == "/robots.txt" else ok(n, p), other=lambda n, p: Reply(404) if p == "/robots.txt" else ok(n, p)) as s:
        clock = FakeClock()
        b = Bench(tmp, name, name + "s", clock=clock, max_wait=0.0, per_group=1)
        both = [s.url["shop"] + "/", s.url["other"] + "/"]
        b.run(web_job(s.url["shop"] + "/first", both, job="first"), **ROBOTS)
        equal("  one strike to begin with", (b.group(s, "shop").policy_strikes, b.group(s, "shop").needs_probe), (1, True))
        shop = [s.url["shop"] + p for p in paths]
        job = web_job([s.url["other"] + "/1", *shop] if first == "other" else shop, both, limits=limits or {"pages": 1})
        if resume:
            run = b.run(job, connector() if connector else None, **ROBOTS).run              # still resting: only the other site answers
            b.close()
            b = Bench(tmp, name, name + "s", clock=clock, max_wait=0.0, per_group=1)
        clock.now += 11
        said[0] = Reply(body=rules, delay=0.15)                 # the other site is faster, and takes the only page
        s.clear()
        if before:
            before(b, job)
        real = runner.Run._handle_lookup

        def handle(self, work, permit, answer):
            for one in [w for w in self.queues.get(work.group.id, ()) if not w.lookup] if aside and s.url["shop"] in work.url else ():
                self._leave(one, "page_limit")
            return real(self, work, permit, answer)
        runner.Run._handle_lookup = handle
        try:
            r = b.run(job, connector() if connector else None, optout=optout, **({"resume": run, "robots_parser": star} if resume else ROBOTS))
        finally:
            runner.Run._handle_lookup = real
        g = b.group(s, "shop")
        mine = [(t["reason"], t["attempted"]) for t in b.records("target") if s.url["shop"] in t["source"]["url"]]
        after_strike.outcomes = r.outcomes
        return (s.paths("shop"), g.policy_strikes, g.needs_probe, r.pending, r.pages), mine[-1:], b


ALLOW, MIXED, DENY = "User-agent: *\nDisallow:\n", "User-agent: *\nDisallow: /shut\n", "User-agent: *\nDisallow: /\n"


@test("#13 #24 Q3 the page budget says nothing about the policy, in either order and over a restart")
def _(tmp):
    number = 0
    for resume in (False, True):
        for aside in (False, True):
            number += 1
            seen, last, b = after_strike(tmp, f"p{number}", ["/open"], ALLOW, aside=aside, resume=resume)
            equal(f"{'put aside' if aside else 'queued'}{', resumed' if resume else ''}: one lookup, no page, the strike is gone", seen, (["/robots.txt"], 0, False, 1, 1))
            equal("  the page waits, unsent, and says why", last, [("page_limit", False)])
    seen, last, b = after_strike(tmp, "m", ["/open"], ALLOW, first="shop", limits={"requests": 1})
    equal("the lookup was the last request: the same", (seen, last), ((["/robots.txt"], 0, False, 1, 0), [("request_limit", False)]))
    for aside in (False, True):
        def content(b, job):
            group = next(iter(b.state._db.execute("SELECT id, label FROM groups WHERE policy_strikes>0")))
            g = b.state.group(group[0])
            g.strikes, g.block_streak = 1, 3
            b.state.save(LimitGroup(group[0], group[1]), g)
        seen, _, b = after_strike(tmp, f"c{aside}", ["/open"], ALLOW, aside=aside, before=content)
        g = b.state._db.execute("SELECT strikes, block_streak, needs_probe FROM groups WHERE strikes>0").fetchone()
        equal("what pages caused stays", (seen[1], *g), (0, 1, 3, 1))


class Secret(type(default_connector())):
    """Its pages need a secret that nobody declared."""

    def seeds(self, job):
        return [Target(url.replace("KEY", "__secret.door__")) for url in job.seeds]


@test("#13 #24 Q3 only a page that waits, may go out and is allowed clears a policy strike")
def _(tmp):
    def finished(b, job):                               # by a run beside this one, or deleted
        real = b.storage.ledger.outstanding
        b.storage.ledger.outstanding = lambda run, key: b.storage.ledger._db.execute("UPDATE targets SET completed=1 WHERE key=?", (key,)) and real(run, key)
    cases = {"one allowed, one denied": (["/open", "/shut"], MIXED, {}, (0, False)), "every path denied": (["/a", "/b"], DENY, {}, (1, True)), "allowed is only a path that nobody asked for": (["/shut/1", "/shut/2"], MIXED, {}, (1, True)),
             "a page whose secret is missing": (["/KEY"], ALLOW, {"connector": Secret}, (1, True)), "a page that another run has finished": (["/open"], ALLOW, {"before": finished}, (1, True))}
    for number, (name, (paths, rules, more, wanted)) in enumerate(cases.items()):
        ends = []
        for aside in (False, True):
            seen, last, b = after_strike(tmp, f"p{number}{aside}", paths, rules, aside=aside, **more)
            equal(f"{name}{', put aside' if aside else ''}: arrivals, strike, probe, pages", (seen[0], *seen[1:3], seen[4]), (["/robots.txt"], *wanted, 1))
            ends.append((after_strike.outcomes, seen[3]))
        equal("  the same results and the same pages left, in either order", ends[0], ends[1])
    seen, last, b = after_strike(tmp, "o", ["/open"], ALLOW, optout=OptOut(["open"]))
    equal("an opted-out page: no lookup at all", seen[:4], ([], 1, True, 0))


@test("#13 Q3 the rules are about the address that goes out, with its secret")
def _(tmp):
    with Sites(shop=lambda n, p: Reply(body="User-agent: *\nDisallow: /private\n") if p == "/robots.txt" else ok(n, p)) as s:
        b = Bench(tmp)
        r = b.run(web_job([s.url["shop"] + "/private-key/a", s.url["shop"] + "/open"]) | {"scope": [s.url["shop"] + "/"]}, secrets={"door": "private-key"}, **ROBOTS)
        equal("arrivals and results", (s.paths("shop"), r.outcomes, {t["reason"] for t in b.records("target")}), (["/robots.txt", "/open"], {"not_verifiable": 1, "ok": 1}, {"robots_disallowed", None}))
        check("the secret is nowhere in the output", "private-key" not in str(b.everything()))


main()
