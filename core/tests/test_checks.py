"""Classifying blocking pages and correcting a documented mistake."""

import json
import re
import shutil
import sqlite3
import threading
import time

from harness import raises, check, equal, main, test
from bench import snapshot, Bench, FakeClock, child, cli, finished, killed, last_run, on_disk, star, web_job
from fake_sites import Reply, Sites, detail
from fixture_connectors import FixtureSearch, FixtureWeb
from gunsmith_core import __version__
from gunsmith_core.checks import classify
from gunsmith_core.job import Grant
from gunsmith_core.keys import LimitGroup, Scope, digest, normalize_url
from gunsmith_core.optout import OptOut
from gunsmith_core.policy import Permit, Policy, Tuning
from gunsmith_core.state import SharedState

ok = lambda n, path: Reply(body=detail("T " + path))
pages = lambda sites, name, n, start=0: [f"{sites.url[name]}/{i}" for i in range(start, start + n)]
PAGE = "<html><head><title>{}</title></head><body>{}</body></html>"
ASKS = PAGE.format("Verify", '<p>Please verify you are human</p><div class="g-recaptcha"></div>')
WAITS = PAGE.format("Just a moment...", "<p>Checking your browser</p>")


# ---------------------------------------------------------------- U1

@test("#17 U1: a changed layout is a missing field, whatever else the page mentions")
def _(tmp):
    extras = {"nothing else": "", "a reCAPTCHA footer": "<footer>This site is protected by reCAPTCHA</footer>", "rate-limit prose": "<p>Our API has a rate limit. Too many requests are refused.</p>",
              "a widget in the contact form": '<form><input name="mail"><textarea></textarea><div class="g-recaptcha"></div></form>', "a script": '<script src="https://widget.example/google.com/recaptcha/api.js"></script>'}
    for number, (name, extra) in enumerate(extras.items()):
        with Sites(shop=lambda n, p: Reply(body=PAGE.format("Shop", f"<h2>Renamed {p}</h2>{extra}"))) as s:
            b = Bench(tmp, f"p{number}", f"s{number}")
            r = b.run(web_job(pages(s, "shop", 6)))
            t = b.records("target")
            equal(f"{name}: arrivals, results", (s.count("shop"), r.outcomes, r.pending), (6, {"not_verifiable": 6}, 0))
            equal("reasons and fields", {(x["reason"], tuple(x["evidence"]["missing"])) for x in t}, {("missing_field", ("title",))})
            equal("no question, no rest, no item, nothing finished", (b.state.checks(), b.group(s, "shop").batch, b.records("item"), b.storage.ledger._one("SELECT SUM(completed) FROM targets")[0]), ([], 0, [], 0))
        with Sites(shop=lambda n, p: Reply(body=PAGE.format("Shop", f"<h1>Good {p}</h1>{extra}"))) as s:
            r = Bench(tmp, f"q{number}", f"t{number}").run(web_job(pages(s, "shop", 6)))
            equal("the same page with its field", (s.count("shop"), r.outcomes), (6, {"ok": 6}))


@test("#17 U1: a page that only asks or waits is a check, and its heading is no data")
def _(tmp):
    screens = {"passive": PAGE.format("Checking your browser", "<h1>Checking your browser</h1>"),
               "interactive": PAGE.format("Verify", '<nav><a href="/">Home</a></nav><header>Shop</header><main><h1>Verify you are human</h1><div class="h-captcha"></div></main><footer>About us</footer>')}
    for kind, screen in screens.items():
        for status in (200, 403, 503):
            with Sites(gate=lambda n, p: Reply(status, screen)) as s:
                b = Bench(tmp, f"{kind}{status}", f"{kind}{status}s", per_group=1)
                r = b.run(web_job(pages(s, "gate", 6)))
                t = b.records("target")[0]
                equal(f"{kind}, {status}", (s.count("gate"), r.outcomes, r.pending, t["reason"]), (1, {"blocked": 1}, 5, f"bot_check_{kind}"))
                equal("items, finished pages", (len(b.records("item")), b.storage.ledger._one("SELECT SUM(completed) FROM targets")[0]), (0, 0))
    with Sites(gate=lambda n, p: Reply(200, detail("An apparent item"), {"cf-mitigated": "challenge"})) as s:
        b = Bench(tmp, "h", "hs", per_group=1)
        r = b.run(web_job(pages(s, "gate", 3)))
        equal("the header made for it wins over an apparent item", (s.count("gate"), r.outcomes, b.records("item")), (1, {"blocked": 1}, []))
    for status in (429, 503):
        with Sites(busy=lambda n, p: Reply(status, PAGE.format("Too many requests", "<h1>Too many requests</h1><p>Our rate limit was reached.</p>"), {"Retry-After": "3000"})) as s:
            b = Bench(tmp, f"r{status}", f"r{status}s", clock=FakeClock(), per_group=1)
            b.run(web_job(pages(s, "busy", 3)))
            equal(f"{status} with rate prose is a rate limit", (s.count("busy"), b.records("target")[0]["reason"], b.state.checks(), b.group(s, "busy").strikes), (1, "rate_limited", [], 1))


@test("#17 U1: the classifier on single pages")
def _(tmp):
    kind = lambda body, title="Shop", headers=None: (c.kind if (c := classify(headers or {}, PAGE.format(title, body))) else None)
    checks = {"a waiting page": (WAITS, "passive"), "a Cloudflare page without its header": (PAGE.format("Just a moment...", "<h1>shop.example.com</h1><h2>Verify you are human by completing the action below.</h2><div class='cf-turnstile'></div><p>shop.example.com needs to review the security of your connection before proceeding.</p><footer>Ray ID: 8f0a Performance &amp; security by Cloudflare</footer>"), "interactive"),
              "a page for browsers without scripts": (PAGE.format("Just a moment...", "<noscript>Enable JavaScript and cookies to continue</noscript>"), "passive"),
              "a Korean page": (PAGE.format("확인", "<p>사람인지 확인하십시오</p>"), "interactive")}
    for name, (page, expected) in checks.items():
        equal(name, classify({}, page).kind, expected)
    nothing = {"a title alone": ("", "Just a moment..."), "an empty page": ("", ""), "a short page": ("<p>Hi</p>", "Shop"), "a login form": ("<form><input type=email><input type=password><div class='g-recaptcha'></div><button>Continue</button></form>", "Sign in"),
               "an invisible badge": ("<div id=root></div><div class='g-recaptcha' data-size='invisible'></div>", "App"), "an article about checks": ("<h2>Why sites say it</h2><p>Checking your browser</p><p>They measure how a browser behaves.</p>", "Blog"),
               "a widget in the footer": ("<main></main><footer><div class='g-recaptcha'></div></footer>", "Shop"), "Access denied": ("<p>Access denied</p>", "Access denied")}
    for name, (body, title) in nothing.items():
        equal(name, kind(body, title), None)
    equal("a page that says nothing else is a check, whatever a selector found (V07)", kind("<p>Verify you are human</p>"), "interactive")
    equal("other content on the page wins", kind("<p>Verify you are human</p><p>Blue glass vase from the north</p>"), None)
    equal("a Vercel challenge header", kind("", headers={"X-Vercel-Mitigated": "challenge"}), "passive")


# ---------------------------------------------------------------- decision 083: a widget beside something else changes nothing

W = '<div class="g-recaptcha" data-sitekey="k"></div>'


def seen(tmp, name, body, options, n=2, **reply):
    """All that a run makes of a site whose pages look like this. A link of theirs leads to an ordinary page."""
    with Sites(shop=lambda _, p: Reply(body=body, **reply) if p.count("/") == 1 else ok(_, p)) as s:
        b = Bench(tmp, name, name + "s", per_group=1)
        r = b.run(web_job(pages(s, "shop", n), **options))
        done = b.storage.ledger._one("SELECT COALESCE(SUM(completed), 0) FROM targets")[0]
        targets = sorted((t["source"]["url"].replace(s.url["shop"], ""), t["outcome"], t["reason"], tuple(t["evidence"].get("missing", ()))) for t in b.records("target"))
        return {"arrivals": s.count("shop"), "outcomes": r.outcomes, "waiting": r.pending, "items": sorted(json.dumps(i["data"], ensure_ascii=False) for i in b.records("item")), "finished": done, "targets": targets,
                "questions": [c.kind for c in b.state.checks()], "alike": [x.pages for x in b.state.suspects()], "rest": b.group(s, "shop").until}


@test("#17 083: the same job with and without a widget beside the content gives the same result")
def _(tmp):
    both = {"fields": {"title": "h1::text", "material": ".material::text"}}
    cases = {"a record": ("Shop", '<h1>Blue vase</h1><p class="material">Stoneware</p>', both, {"ok": 2}, None), "a title is all that the job wants": ("Shop", "<h1>Vase catalogue</h1>", {}, {"ok": 2}, None),
             "a required value is not there": ("Shop", "<h1>Blue vase</h1><p>Stoneware</p>", both | {"expected": {"fields": ["title", "material"]}}, {"not_verifiable": 2}, "missing_field"), "its heading became an h2": ("Shop", "<h2>Blue vase</h2><p>Stoneware</p>", {}, {"not_verifiable": 2}, "missing_field"),
             "an ordinary page under an awkward title": ("Are you a robot?", "<h1>Robot T-shirt</h1><p>Soft cotton.</p>", {}, {"ok": 2}, None), "a request to verify in the middle of a page": ("Shop", "<h1>Studio Kim</h1><p>Verify you are human</p><p>Open ten to six.</p>", {}, {"ok": 2}, None),
             "a request to verify in an aside of the site": ("Shop", "<h1>Studio Kim</h1><aside><h3>Verify you are human</h3></aside>", {}, {"ok": 2}, None),
             "a list whose links are followed": ("Shop", '<article><a href="/w/1">Tide</a> <a href="/w/2">Pier</a></article>', {"detail_links": "article a[href]"}, {"ok": 4}, None),
             "a list that holds the data": ("Shop", '<ul id="list"><li data-id="1" data-title="Tide">Tide</li><li data-id="2" data-title="Pier">Pier</li></ul>', {"rows": True}, {"ok": 2}, None),
             "a search box and nothing else to read": ("Shop", '<h2></h2><form role="search"><input name="q"><button>Go</button></form>', {}, {"not_verifiable": 2}, "missing_field"),
             "a name and a request, and nothing else": ("Shop", "<h1>Vase catalogue</h1><p>Please verify you are human</p>", {}, {"not_verifiable": 2}, "possible_bot_check"),
             "a page that cannot be told from a check": ("Shop", "<h1>Verify you are human</h1><p>We use this step to keep our shop safe.</p>", {}, {"not_verifiable": 2}, "possible_bot_check")}
    places = {"loose": "{}" + W, "in a form with a button": "{}<form action=/x method=post>" + W + "<button>Send</button></form>", "above it": W + "{}", "in the header of the site": "<header>" + W + "</header>{}", "in the footer": "{}<footer>" + W + "</footer>"}
    for number, (name, (title, body, options, outcomes, reason)) in enumerate(cases.items()):
        plain = seen(tmp, f"p{number}", PAGE.format(title, body), options)
        equal(f"{name}, no widget", (plain["outcomes"], {t[2] for t in plain["targets"] if t[1]}, plain["questions"]), (outcomes, {reason}, []))
        for i, (place, put) in enumerate(places.items()):
            equal(f"  {place}: the same", seen(tmp, f"q{number}{i}", PAGE.format(title, put.format(body)), options), plain)


FALLBACK = '<noscript><div><iframe src="https://widget.example/google.com/recaptcha/api/fallback?k=k"></iframe><textarea id="g-recaptcha-response" name="g-recaptcha-response"></textarea></div></noscript>'
WIDGETS = {  # as the providers and common plugins write them, or as they are once their scripts ran
    "reCAPTCHA and its fallback": W + FALLBACK, "hCaptcha, both its fields": '<div class="h-captcha"><iframe src="https://assets.example/hcaptcha.com/c"></iframe><textarea name="g-recaptcha-response"></textarea><textarea name="h-captcha-response"></textarea></div>',
    "hCaptcha, its field beside it": '<div class="h-captcha"></div><textarea name="h-captcha-response"></textarea>', "Turnstile, a hidden field": '<div class="cf-turnstile"><input type="hidden" name="cf-turnstile-response"></div>',
    "a text box of the widget": '<div class="captcha-display"><div><img src="/c"></div><input type="text" name="code"></div>'}


@test("#17 #18 083: the field of a widget is nothing that the visitor is asked for")
def _(tmp):
    marked = '<meta property="og:type" content="product">'
    for number, (name, widget) in enumerate(WIDGETS.items()):
        alone = {"alone": widget, "in a form with a button": f"<form action=/x method=post>{widget}<button>Continue</button></form>", "under a request, on a page marked as a product": f"{marked}<h1>Verify you are human</h1>{widget}"}
        equal(f"{name}: {', '.join(alone)}", [(x["arrivals"], x["items"], x["questions"]) for x in (seen(tmp, f"a{number}{i}", PAGE.format("Shop", body), {}) for i, body in enumerate(alone.values()))], [(1, [], ["interactive"])] * 3)
        equal("  beside a heading, and in a form that asks for something", [(x["outcomes"], x["questions"]) for x in (seen(tmp, f"b{number}{i}", PAGE.format("Shop", "<h1>Studio Kim</h1>" + body), {}) for i, body in enumerate((widget, f'<form><input type="email" name="mail">{widget}</form>')))], [({"ok": 2}, [])] * 2)


@test("#17 083 known limits: what the core does not judge beside a widget")
def _(tmp):
    both = {"fields": {"title": "h1::text", "material": ".material::text"}}
    misled = seen(tmp, "a", PAGE.format("Shop", f'<h1>Vase catalogue</h1><p class="material">Tick the box to unlock the file.</p>{W}'), both)
    equal("a text about the widget where the job reads a value is stored as that value", (misled["outcomes"], misled["items"][0], misled["questions"]), ({"ok": 2}, '{"title": "Vase catalogue", "material": "Tick the box to unlock the file."}', []))
    foreign = seen(tmp, "b", PAGE.format("Boutique", f"<h1>Vérifiez que vous êtes un être humain</h1>{W}"), {})
    equal("a request in words that no phrase covers, under an ordinary title, is a heading like any other", (foreign["outcomes"], foreign["items"][0], foreign["questions"]), ({"ok": 2}, '{"title": "Vérifiez que vous êtes un être humain"}', []))


@test("#1 #17 #18 083: a page that only verifies is a check wherever it says so, and is neither data nor a recovery")
def _(tmp):
    screens = {"in the header of the site, over an empty main part": ('<header><h1>Verify you are human</h1><div class="h-captcha"></div></header><main></main>', "Shop"), "in the main part": ('<header>Shop</header><main><h1>Verify you are human</h1><div class="h-captcha"></div></main>', "Shop"),
               "a widget alone in the main part, in any language": ('<header>Boutique</header><main><div class="h-captcha"></div></main>', "Vérification"), "beside links to help and privacy": (f'<h1>Verify you are human</h1>{W}<article><a href="/w/help">Help</a> <a href="/w/privacy">Privacy</a></article>', "Shop"),
               "waiting, with a widget and such links": (f'<h1>Checking your browser</h1>{W}<article><a href="/w/help">Help</a> <a href="/w/privacy">Privacy</a></article>', "Shop")}
    for number, (name, (body, title)) in enumerate(screens.items()):
        for i, options in enumerate(({}, {"detail_links": "article a[href]"})):
            got = seen(tmp, f"p{number}{i}", PAGE.format(title, body), options, n=3)
            equal(f"{name}{', as a list' if i else ''}", (got["arrivals"], got["outcomes"], got["waiting"], got["items"], got["finished"], got["questions"]), (1, {"blocked": 1}, 2, [], 0, ["interactive"]))
        turn = [Reply(429, headers={"Retry-After": "10"})]
        with Sites(shop=lambda n, p: turn[0]) as s:
            b = Bench(tmp, f"r{number}", f"r{number}s", clock=FakeClock(), per_group=1, max_wait=0.0)
            b.run(web_job(pages(s, "shop", 3)))
            b.clock.now += 11
            turn[0] = Reply(body=PAGE.format(title, body))
            b.run(web_job(pages(s, "shop", 3)))
            g = b.group(s, "shop")
            equal("  after a rest: the strike stays, and the site is held", (s.count("shop"), g.strikes, g.needs_probe, [c.kind for c in b.state.checks()]), (2, 1, True, ["interactive"]))


@test("#1 #17 #18 083: pages and screens whose head or body has no tag of its own, as HTML allows")
def _(tmp):
    forms = {"all tags": "<!doctype html><html><head><title>{}</title><meta charset=utf-8></head><body>{}</body></html>", "no end of the head": "<!doctype html><html><head><title>{}</title><meta charset=utf-8><body>{}</body></html>",
             "no body": "<!doctype html><html><head><title>{}</title><meta charset=utf-8></head>{}</html>", "neither": "<!doctype html><html><head><title>{}</title><meta charset=utf-8>{}</html>"}
    fields = {"fields": {"title": ".name::text"}}
    for number, (name, form) in enumerate(forms.items()):
        waits = [seen(tmp, f"a{number}{i}", form.format("Just a moment...", text), {}) for i, text in enumerate(("Checking your browser", "\n  Checking your browser\n", "<div>Checking your browser</div>"))]
        equal(f"{name}: a waiting page, its text bare, after a line break and in a box", [(x["arrivals"], x["outcomes"], x["questions"]) for x in waits], [(1, {"blocked": 1}, ["passive"])] * 3)
        equal("  a request with a widget, and a widget alone", [(x["arrivals"], x["questions"]) for x in (seen(tmp, f"b{number}{i}", form.format("Shop", f"<main>{body}</main>"), {}) for i, body in enumerate(("<h1>Verify you are human</h1>" + W, W)))], [(1, ["interactive"])] * 2)
        for i, title in enumerate(("Aviary", "Just a moment...")):
            bird = seen(tmp, f"c{number}{i}", form.format(title, '<h1>Birds</h1><p class="name">Tern bell</p><p>Open on weekdays until noon.</p><footer><div class="h-captcha"></div></footer>'), fields)
            equal(f"  a declared value under the title {title!r}", (bird["outcomes"], bird["items"][0], bird["questions"]), ({"ok": 2}, '{"title": "Tern bell"}', []))
        bird = seen(tmp, f"d{number}", form.format("Aviary", '<p class="name">Tern bell</p><p>Open on weekdays until noon.</p><footer><div class="h-captcha"></div></footer>'), fields)
        equal("  and without any heading", (bird["outcomes"], bird["items"][0]), ({"ok": 2}, '{"title": "Tern bell"}'))
    equal("blank space alone ends no head", classify({}, "<html><head><title>Just a moment...</title>\n   <script>1</script>\n  </head><body></body></html>"), None)


# ---------------------------------------------------------------- U3

@test("#17 U3: 403 with the title Access denied is an ordinary refusal")
def _(tmp):
    with Sites(shut=lambda n, p: Reply(403, PAGE.format("Access denied", "<h1>Access denied</h1>"))) as s:
        b = Bench(tmp, per_group=1)
        r = b.run(web_job(pages(s, "shut", 6)))
        equal("five arrivals, five refusals, one waiting", (s.count("shut"), r.outcomes, r.pending), (5, {"blocked": 5}, 1))
        equal("why", ({(t["reason"], t["evidence"]["status"]) for t in b.records("target") if t["outcome"]}, b.state.checks()), ({("refused", 403)}, []))
    evidence = {"a header": Reply(403, PAGE.format("Access denied", "no"), {"cf-mitigated": "challenge"}), "a screen": Reply(403, PAGE.format("Access denied", '<div class="g-recaptcha"></div>'))}
    for number, (name, reply) in enumerate(evidence.items()):
        with Sites(shut=lambda n, p: reply) as s:
            b = Bench(tmp, f"p{number}", f"s{number}", per_group=1)
            r = b.run(web_job(pages(s, "shut", 6)))
            equal(f"with {name}: one arrival", (s.count("shut"), r.outcomes, r.pending, len(b.state.checks())), (1, {"blocked": 1}, 5, 1))


# ---------------------------------------------------------------- U2: recording

WHY = "I opened the page and it was the shop\nown browser, 23 December\nyes\n"


class Gate:
    """A site that shows a check until told otherwise, and one page or answer per path after that."""

    def __init__(self, then=ok, pause: float = 0.0):
        self.up, self.then, self.pause = True, then, pause

    def __call__(self, n, path):
        if path == "/robots.txt":
            return Reply(body="User-agent: *\nDisallow: /0\n")
        if self.up:
            return Reply(200, ASKS)
        reply = self.then(n, path)
        reply.delay = self.pause
        return reply


def mistaken(tmp, s, n=6, name="p", revisit="once", **tuning):
    """A run that was stopped by a check. Returns the bench, the job, the site's label and the occurrence."""
    b = Bench(tmp, name, name + "s", per_group=tuning.pop("per_group", 1), **tuning)
    job = web_job(pages(s, "gate", n), revisit=revisit)
    b.run(job)
    s.clear()
    return b, job, s.url["gate"][7:], b.state.checks()[0]


def decisions(b) -> list:
    return [tuple(r) for t in ("checks", "corrections", "confirmations") for r in b.state._db.execute(f"SELECT * FROM {t}")]


def correct(tmp, label, number, typed=WHY, state="ps", *more):
    return cli(tmp, "bot-check", "correct", label, str(number), *more, typed=typed, state=state)


@test("#18 U2 recording: what is asked, what is kept, and that nothing is sent")
def _(tmp):
    gate = Gate()
    with Sites(gate=gate) as s:
        b, job, label, c = mistaken(tmp, s)
        equal("the occurrence knows its page", (c.job, c.target), (digest("job", "demo", "job"), digest("target", "demo", "job", normalize_url(s.url["gate"] + "/0"))))
        before = decisions(b)
        refused = {"a pipe that says yes": None, "silence": "\n", "no reason": "\nseen\nyes\n", "no evidence": "a shop\n\nyes\n", "a reason that is only a secret": "token=abc123\n\nyes\n", "a typed no": "a shop\nseen\nno\n"}
        for name, typed in refused.items():
            code, text = correct(tmp, label, c.id, typed)
            equal(name, (code != 0, decisions(b) == before), (True, True))
        wrong = {"another number": (label, c.id + 1), "no such site": ("other.example", c.id)}
        for name, (where, number) in wrong.items():
            equal(name, (correct(tmp, where, number)[0] != 0, decisions(b) == before), (True, True))
        (tmp / ".env").write_text("KEY=Fixture-Value\n")
        code, text = correct(tmp, label, c.id, "It is a shop, see https://u:pw@shop.example/a?u=4711 with Fixture-Value\nmy browser, token=Zz9 and FixtureOnly1234567890abcdefgh\nyes\n", "ps", "--project", str(tmp / "p"), "--env", str(tmp / ".env"))
        check("shown before the question", all(x in text for x in (f"Occurrence {c.id} on {label}", "status 200; verification screen", s.url["gate"] + "/0", "6 pages waiting", "sends nothing now")), text)
        f = b.state.corrections()[0]
        equal("recorded", (code, f.check, f.group, f.job, f.target, f.state), (0, c.id, c.group, c.job, c.target, "recorded"))
        check("with a time and the reasons", abs(f.recorded - time.time()) < 60 and "It is a shop" in f.reason and "my browser" in f.reference, f)
        equal("without what may be secret", [x for x in ("pw@", "4711", "Fixture-Value", "Zz9", "Abcdefghij") if x in f.reason + f.reference + on_disk(tmp / "ps")], [])
        now = b.state.checks()[0]
        equal("the question, its answer and the refused page stay as they were", (now.state, now.id, b.records("target")[0]["outcome"]), ("open", c.id, "blocked"))
        code, text = correct(tmp, label, c.id)
        equal("a second correction of the same occurrence", (code, text.strip(), len(b.state.corrections())), (1, "this occurrence was already corrected once", 1))
        check("the list says so", "corrected, not looked at yet" in cli(tmp, "bot-check", "list", state="ps")[1])
        equal("arrivals after all this", s.count("gate"), 0)


@test("#18 U2 recording: occurrences that cannot be corrected, and commands that correct nothing")
def _(tmp):
    with Sites(gate=Gate()) as s:
        b, job, label, c = mistaken(tmp, s)
        cli(tmp, "bot-check", "decline", label, typed="", state="ps")
        cli(tmp, "bot-check", "approve", label, typed="yes\n", state="ps")
        cli(tmp, "release", label, typed="yes\n", state="ps")
        equal("decline, approve and release make no correction", (b.state.corrections(), b.run(job).requests), ([], 0))
        b.state.claim(b.state.checks()[0], b.state.checks()[0].version)
        before = decisions(b)
        equal("a used approval", (correct(tmp, label, c.id)[0], decisions(b) == before), (1, True))
        newer = b.state.open_check(LimitGroup(c.group, label), "interactive", time.time(), job=c.job, target=c.target)
        before = decisions(b)
        equal("an occurrence that was followed by another", (correct(tmp, label, c.id)[0], decisions(b) == before), (1, True))
        b.state.close_checks(c.group, "content", time.time())
        before = decisions(b)
        equal("one that is closed", (correct(tmp, label, newer)[0], decisions(b) == before), (1, True))
        passive = b.state.open_check(LimitGroup(c.group, label), "passive", time.time(), job=c.job, target=c.target)
        before = decisions(b)
        equal("a passive one", (correct(tmp, label, passive)[0], decisions(b) == before), (1, True))


OLD_STATE = """
CREATE TABLE groups (id TEXT PRIMARY KEY, label TEXT NOT NULL, local_until REAL NOT NULL, provider_until REAL NOT NULL, strikes INTEGER NOT NULL,
    policy_strikes INTEGER NOT NULL, block_streak INTEGER NOT NULL, needs_probe INTEGER NOT NULL, dropped INTEGER NOT NULL, batch INTEGER NOT NULL);
CREATE TABLE checks (id INTEGER PRIMARY KEY, grp TEXT NOT NULL, label TEXT NOT NULL, kind TEXT NOT NULL, opened REAL NOT NULL, waiting INTEGER NOT NULL,
    state TEXT NOT NULL, answered REAL, version TEXT);
CREATE TABLE confirmations (id INTEGER PRIMARY KEY, kind TEXT NOT NULL, subject TEXT NOT NULL, ceiling INTEGER, expires REAL, recorded REAL NOT NULL);
"""


def as_written_by_0_1_0(directory) -> None:
    """The same facts in the tables of a previous schema, which did not say what an occurrence was about."""
    new = sqlite3.connect(directory / "state.sqlite")
    groups = new.execute("SELECT id, label, MAX(local_until, check_until), provider_until, strikes, policy_strikes, block_streak, needs_probe, dropped, batch FROM groups").fetchall()
    checks = new.execute("SELECT id, grp, label, kind, opened, waiting, state, answered, version FROM checks").fetchall()
    new.close()
    shutil.rmtree(directory)
    directory.mkdir(mode=0o700)
    old = sqlite3.connect(directory / "state.sqlite")
    (directory / "state.sqlite").chmod(0o600)
    old.executescript(OLD_STATE)
    old.executemany("INSERT INTO groups VALUES (?,?,?,?,?,?,?,?,?,?)", groups)
    old.executemany("INSERT INTO checks VALUES (?,?,?,?,?,?,?,?,?)", checks)
    old.commit()
    old.close()


@test("#18 legacy checks cannot be adopted or changed")
def _(tmp):
    for width in (1, 2):
        root = tmp / str(width)
        with Sites(gate=lambda n, p: Reply(200, ASKS, delay=0.05)) as s:
            b, job, label, c = mistaken(root, s, per_group=width)
            equal("known number of refused pages", len([t for t in b.records("target") if t["outcome"]]), width)
            b.close()
            as_written_by_0_1_0(root / "ps")
            before = snapshot(root)
            raises("incompatible state", RuntimeError, lambda: Bench(root, "p", "ps"))
            check("no write on open", snapshot(root) == before)
            check("no old approval", correct(root, label, c.id, WHY, "ps", "--project", str(root / "p"))[0] != 0)
            check("old files unchanged", snapshot(root) == before)
            equal("no network retry", s.count("gate"), 0)


# ---------------------------------------------------------------- U2: the one request

@test("#18 U2 dispatch: the page is fetched once and alone; the expected content opens the site again")
def _(tmp):
    gate = Gate(pause=0.05)
    with Sites(gate=gate, free=ok, held=lambda n, p: Reply(200, ASKS)) as s:
        b, job, label, c = mistaken(tmp, s, per_group=2)
        b.run(web_job(pages(s, "held", 2), job="other"))
        held = b.state.check_for("site:" + s.url["held"][7:])
        s.clear()
        gate.up = False
        correct(tmp, label, c.id)
        r = b.run(job | {"seeds": job["seeds"] + pages(s, "free", 2), "scope": job["scope"] + [s.url["free"] + "/"]})
        t = s.times("gate")
        equal("outcomes", (r.outcomes, r.pending, len(b.records("item"))), ({"ok": 8}, 0, 8))
        equal("first the page in question", s.paths("gate")[0], "/" + b.storage.reference(c.target)["url"].rsplit("/", 1)[1])
        check("alone: the next request came after its answer", t[1] - t[0] >= 0.05, t[1] - t[0])
        equal("arrivals", (s.count("gate"), s.count("free")), (6, 2))
        f = b.state.corrections()[0]
        equal("the correction is used up", (f.state, f.result), ("finished", "ok/content"))
        g = b.group(s, "gate")
        equal("the site is open", (g.dropped, g.needs_probe, g.check_until, b.state.check_for(c.group)), (False, False, 0.0, None))
        row = b.state._db.execute("SELECT state, closed_by FROM checks WHERE id=?", (c.id,)).fetchone()
        equal("the question was never answered, and that stays on record", tuple(row), ("open", "correction"))
        equal("both looks are on record", sorted(x["outcome"] for x in b.everything("target") if x["key"] == c.target), ["blocked", "ok"])
        equal("another site with a check stays held", (b.state.check_for(held.group).id, s.count("held")), (held.id, 0))


@test("#18 U2 dispatch: anything but the content ends it, under its own name and without a second request")
def _(tmp):
    cases = {
        "a check again": (lambda n, p: Reply(200, ASKS), "blocked", "bot_check_interactive"), "a waiting page": (lambda n, p: Reply(200, WAITS), "blocked", "bot_check_passive"),
        "a refusal": (lambda n, p: Reply(403, detail("no")), "blocked", "refused"), "a rate limit": (lambda n, p: Reply(429, headers={"Retry-After": "1"}), "blocked", "rate_limited"),
        "a missing field": (lambda n, p: Reply(body=detail(None)), "not_verifiable", "missing_field"), "a redirect": (lambda n, p: Reply(302, headers={"Location": "/elsewhere"}), "not_verifiable", "redirect_not_followed"),
        "no answer": (lambda n, p: Reply(drop=True), "failed", "connection"), "an error": (lambda n, p: Reply(500), "failed", "server_error"), "not found": (lambda n, p: Reply(404), "absent", "not_found")}
    for number, (name, (then, outcome, reason)) in enumerate(cases.items()):
        gate = Gate(then)
        with Sites(gate=gate) as s:
            b, job, label, c = mistaken(tmp, s, name=f"p{number}")
            state = f"p{number}s"
            gate.up = False
            correct(tmp, label, c.id, WHY, state)
            r = b.run(job)
            t = [x for x in b.records("target") if x["key"] == c.target][-1]
            equal(name, (s.count("gate"), t["outcome"], t["reason"], b.state.corrections()[0].result), (1, outcome, reason, f"{outcome}/{reason}"))
            gate.then = ok
            cli(tmp, "release", label, typed="yes\n", state=state)
            time.sleep(1.0 if name == "a rate limit" else 0)
            b.run(job), b.run(job, resume=r.run)
            latest = b.state.checks()[0]
            equal("  the site stays held", (s.count("gate"), latest.kind, latest.state, latest.id > c.id), (1, "interactive", "open", "check" in reason))
            equal("  the old occurrence cannot be corrected again", (correct(tmp, label, c.id, WHY, state)[0], len(b.state.corrections())), (1, 1))
            if "check" in reason:
                equal("  the new one is a new question", ([o[0] for o in b.state.observations(latest.id)], correct(tmp, label, latest.id, WHY, state)[0]), ([reason.rsplit("_", 1)[1]], 0))
                equal("  and can be corrected in its turn", (b.run(job).outcomes, s.count("gate")), ({"ok": 6}, 7))


@test("#18 U2 dispatch: a crash after the claim uses the correction up")
def _(tmp):
    gate = Gate()
    with Sites(gate=gate) as s:
        b, job, label, c = mistaken(tmp, s)
        gate.up = False
        correct(tmp, label, c.id)
        check("killed", killed(child(tmp, job, "p", "ps", kill="sent", tuning={"per_group": 1})))
        equal("one arrival, claimed, no result", (s.count("gate"), b.state.corrections()[0].state, b.state.corrections()[0].result), (1, "claimed", None))
        b.run(job, resume=last_run(tmp)), b.run(job)
        equal("no replay by a resumed or a fresh run", (s.count("gate"), b.state.checks()[0].id), (1, c.id))
        check("the operator can see it", "the look was interrupted" in cli(tmp, "bot-check", "list", state="ps")[1])


@test("#18 U2 dispatch: many at once, one request")
def _(tmp):
    gate = Gate(lambda n, p: Reply(403, detail("no")), pause=0.1)
    with Sites(gate=gate) as s:
        b, job, label, c = mistaken(tmp, s)
        gate.up = False
        correct(tmp, label, c.id)
        both = [child(tmp, job, "p", "ps", tuning={"per_group": 1}) for _ in range(3)]
        [finished(x) for x in both]
        equal("three processes", (s.count("gate"), b.state.corrections()[0].state), (1, "finished"))
    b = Bench(tmp, "q", "qs", clock=FakeClock())
    group = LimitGroup("site:x.example", "x.example")
    wins, responses = [], []
    for number in range(21):
        run, target = f"r{number}", f"t{number}"
        b.storage.ledger.open_run(run, "j", 0.0, {}, {})
        occurrence = b.state.open_check(group, "interactive", 0.0, job="j", target=target)
        b.state._db.execute("INSERT INTO corrections (check_id, grp, job, target, reason, reference, recorded, version, state) VALUES (?,?,'j',?,'r','e',0,?,'recorded')", (occurrence, group.id, target, __version__))
        policy = Policy(state=b.state, ledger=b.storage.ledger, run=run, job="j", limits={"requests": 9, "pages": 9, "spend": None}, scope=Scope(["http://x.example/"]),
                        tuning=Tuning(delay=0.0, per_group=9, overall=9), clock=b.clock)
        if number == 20:
            # A mismatched release cannot use the correction. Restore the fixture for a positive control.
            record = b.state.correction_for(occurrence)
            b.state._db.execute("UPDATE corrections SET version='old' WHERE id=?", (record.id,))
            check("stale correction refused", not b.state.claim_correction(record, b.clock.time()))
            b.state._db.execute("UPDATE corrections SET version=? WHERE id=?", (__version__, record.id))
            first = policy.check(group, "http://x.example/", target=target)
            check("eligible page admitted", isinstance(first, Permit) and first.correction == record.id)
            policy.close()
            break
        barrier, got = threading.Barrier(6), []

        def go(key):
            barrier.wait(timeout=10)
            got.append(policy.check(group, "http://x.example/", target=key))
        threads = [threading.Thread(target=go, args=(target if i % 2 else "another",)) for i in range(6)]
        [t.start() for t in threads], [t.join() for t in threads]
        policy.close()
        responses.append(len(got))
        wins.append([(g.target, g.correction is not None) for g in got if isinstance(g, Permit)])
    equal("all six threads returned in every contested round", responses, [6] * 20)
    # Another page that comes first closes the group for this run; the correction is then still unused.
    check("20 rounds of six threads: never more than one permit, and only for the page it names", all(len(w) <= 1 and all(t.startswith("t") and c for t, c in w) for w in wins) and any(wins), wins)


@test("#18 U2 dispatch: no pass step is called, whatever was answered")
def _(tmp):
    calls = []

    class Passing(FixtureWeb):
        def pass_step(self, label):
            calls.append(label)
            return True
    gate = Gate(lambda n, p: Reply(403, detail("no")))
    with Sites(gate=gate) as s:
        b, job, label, c = mistaken(tmp, s)
        cli(tmp, "bot-check", "approve", label, typed="yes\n", state="ps")
        equal("corrected after an approval", correct(tmp, label, c.id)[0], 0)
        gate.up = False
        b.run(job, Passing()), b.run(job, Passing())
        equal("calls, arrivals, the answer on record", (calls, s.count("gate"), b.state.checks()[0].state), ([], 1, "approved"))


# ---------------------------------------------------------------- U2: everything else still holds

@test("#18 U2 restrictions: each of them keeps the page from being fetched, and the correction unused")
def _(tmp):
    def case(name, number, change=None, arrivals=(), later=None, revisit="once", **run):
        gate = Gate()
        with Sites(gate=gate, free=ok) as s:
            clock = FakeClock(time.time())
            b, job, label, c = mistaken(tmp, s, name=f"p{number}", clock=clock, revisit=revisit)
            gate.up = False
            equal(f"{name}: recorded", correct(tmp, label, c.id, WHY, f"p{number}s")[0], 0)
            job = change(s, b, job) if change else job
            r = b.run(job, **run)
            equal("  arrivals", s.paths("gate"), list(arrivals))
            equal("  the correction is unused, the site held", (b.state.corrections()[0].state, b.state.checks()[0].id), ("recorded", c.id))
            if later:
                later(s, b, job, r, clock)

    case("the scope no longer holds it", 1, lambda s, b, job: web_job(pages(s, "free", 1)))
    case("another job, whose robots lookup may not go out either", 2, lambda s, b, job: job | {"job": "another"}, robots_txt_obey=True, robots_parser=star)
    case("the same job, which no longer asks for that page", 3, lambda s, b, job: job | {"seeds": pages(s, "gate", 3, 7)}, revisit="every_run")
    case("an opt-out", 4, optout=OptOut(["0"]))
    case("robots.txt", 5, arrivals=["/robots.txt"], robots_txt_obey=True, robots_parser=star)

    def provider(s, b, job):
        g = b.group(s, "gate")
        g.provider_until = b.clock.now + 3000
        b.state.save(LimitGroup("site:" + s.url["gate"][7:], s.url["gate"][7:]), g)
        return job

    def after(s, b, job, r, clock):
        clock.now += 3001
        equal("  when it is over: fetched once, then the rest", (b.run(job).outcomes, s.paths("gate")[0], s.count("gate")), ({"ok": 6}, "/0", 6))
    case("a wait that the site asked for", 6, provider, later=after)

    def local(s, b, job):
        g = b.group(s, "gate")
        g.local_until = b.clock.now + 5000
        b.state.save(LimitGroup("site:" + s.url["gate"][7:], s.url["gate"][7:]), g)
        return job
    case("a rest with another cause", 7, local)
    case("no request left", 8, lambda s, b, job: job | {"seeds": pages(s, "free", 1) + job["seeds"], "scope": job["scope"] + [s.url["free"] + "/"], "limits": {"requests": 1}})

    class Member(FixtureWeb):
        login = ("shop.example", "synthetic")
    case("no login confirmation", 9, connector=Member())


@test("#18 U2 restrictions: a paid page needs its money confirmed at that moment")
def _(tmp):
    found = json.dumps({"organic": [{"link": "https://m.example/a", "title": "a"}, {"link": "https://m.example/b", "title": "b"}]})
    gate = {"up": True}
    with Sites(api=lambda n, p: Reply(200, ASKS) if gate["up"] else Reply(body=found, headers={"Content-Type": "application/json"})) as s:
        url = s.url["api"] + "/search"
        job = {"version": 1, "project": "demo", "job": "search", "capability": "web_search", "seeds": [url], "scope": [url], "revisit": "every_run", "limits": {}, "expected": {"fields": ["link", "title"], "count": 2, "empty_ok": False},
               "options": {"query": "q", "country": "gb", "language": "en", "page": 1, "pagination": "none"}}
        b = Bench(tmp, "p", "ps", clock=FakeClock(time.time()))
        b.run(job, FixtureSearch(), Grant((url,), spend=1, cost_per_request=1))
        c = b.state.checks()[0]
        s.clear()
        gate["up"] = False
        equal("recorded for the provider", correct(tmp, c.group, c.id)[0], 0)
        ask = Grant((url,), cost_per_request=1)
        equal("without a confirmation", (b.run(job, FixtureSearch(), ask).stop, s.count("api"), b.state.corrections()[0].state), ("needs_confirmation", 0, "recorded"))
        cli(tmp, "confirm", "cost", "--project", "demo", "--job", "search", "--credential", "fixture-search", "main", "--ceiling", "3", "--hours", "1", typed="yes\n", state="ps")
        b.clock.now += 3700
        equal("with one that has ended", (b.run(job, FixtureSearch(), ask).stop, s.count("api"), b.state.corrections()[0].state), ("needs_confirmation", 0, "recorded"))
        b.clock.now -= 3700
        r = b.run(job, FixtureSearch(), ask)
        equal("with a valid one: one paid request", (s.count("api"), r.outcomes, r.spent, b.state.checks()), (1, {"ok": 1}, 1.0, []))


@test("#15 #18 a forgotten page takes its digests out of the checks and corrections too")
def _(tmp):
    from gunsmith_core.deletion import forget
    with Sites(gate=Gate()) as s:
        b, job, label, c = mistaken(tmp, s)
        correct(tmp, label, c.id)
        forget(s.url["gate"] + "/0", b.storage, b.state)
        b.state._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        rows = [tuple(r) for t in ("checks", "observations", "corrections") for r in b.state._db.execute(f"SELECT * FROM {t}")]
        equal("rows that still hold the page", [r for r in rows if c.target in r], [])
        equal("the question about the site stays", (b.state.checks()[0].id, b.state.checks()[0].target), (c.id, None))
        equal("and the correction allows nothing any more", (b.run(job, optout=OptOut([s.url["gate"] + "/0"])).requests, s.count("gate")), (0, 0))


main()
