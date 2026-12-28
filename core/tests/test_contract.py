"""The job contract and what guards it: jobs, money, opt-outs, secrets, bot checks, robots, evidence."""

import importlib
import importlib.util
import inspect
import json
import pkgutil
import re
import sqlite3
import subprocess
import os
import sys
import threading
import time

from harness import ROOT, command, check, equal, main, test
from bench import Bench, FakeClock, child, cli, dump, killed, last_run, on_disk, star, web_job
from fake_sites import Reply, Sites, detail, listing
from fixture_connectors import FixtureSearch, FixtureWeb, OtherEngine
from gunsmith_core.connector import Target
from gunsmith_core.deletion import forget
from gunsmith_core.job import Grant
from gunsmith_core.keys import LimitGroup, Scope, credential_group, site_group
from gunsmith_core.optout import OptOut
from gunsmith_core.policy import Permit, Policy, Tuning
from gunsmith_core.state import SharedState

ok = lambda n, path: Reply(body=detail("T " + path))
pages = lambda sites, name, n, start=0: [f"{sites.url[name]}/{i}" for i in range(start, start + n)]
JSON = {"Content-Type": "application/json"}
found = lambda *links: json.dumps({"organic": [{"link": x, "title": x[-1]} for x in links]})


def search_job(url, query="museum catalog", *, spend=1, **limits) -> dict:
    return {"version": 1, "project": "demo", "job": "search", "capability": "web_search", "seeds": [url], "scope": [url], "revisit": "every_run",
            "limits": {"requests": 5, "pages": 5, "seconds": 30, "spend": spend} | limits, "expected": {"fields": ["link", "title", "position"], "count": 2, "empty_ok": False},
            "options": {"query": query, "country": "gb", "language": "en", "page": 1, "pagination": "none"}}


def last(bench, report=None):
    return {r["source"]["url"].split("/", 3)[3]: r for r in bench.records("target", report)}


# ---------------------------------------------------------------- the job

@test("The two jobs of section 2.3 go through one entry point; a job that breaks its grant sends nothing")
def _(tmp):
    with Sites(shop=lambda n, p: Reply(body=listing(["/catalog/1", "/catalog/2"])) if p == "/catalog" else ok(n, p),
               api=lambda n, p: Reply(body=found("https://m.example/a", "https://m.example/b"), headers=JSON)) as s:
        catalog = {"version": 1, "project": "demo", "job": "catalog", "capability": "http_list", "seeds": [s.url["shop"] + "/catalog"],
                   "scope": [s.url["shop"] + "/catalog"], "revisit": "every_run", "limits": {"requests": 25, "pages": 20, "seconds": 60, "spend": 0},
                   "expected": {"fields": ["title"], "count": None, "empty_ok": False},
                   "options": {"detail_links": "article a[href]", "detail_revisit": "once", "fields": {"title": "h1::text"}, "pagination": "none"}}
        b = Bench(tmp)
        equal("web job", (b.run(catalog).outcomes, b.titles()), ({"ok": 3}, ["T /catalog/1", "T /catalog/2"]))
        url = s.url["api"] + "/search"
        r = b.run(search_job(url), FixtureSearch(), Grant((url,), spend=1, cost_per_request=1))
        equal("search job", (r.outcomes, r.spent, s.count("api"), len(b.records("item"))), ({"ok": 1}, 1.0, 1, 2))
        heard = json.loads(s.hits[-1].headers["body"])
        equal("query, country, language and page were sent", heard, {"q": "museum catalog", "gl": "gb", "hl": "en", "page": 1})
        s.clear()
        grant = Grant((s.url["shop"] + "/catalog",), requests=50, seconds=100)
        bad = {
            "scope_exceeds_grant": {"scope": [s.url["shop"] + "/"]}, "seed_out_of_scope": {"seeds": [s.url["shop"] + "/catalogue"]},
            "limits_exceed_grant": {"limits": {"requests": 51}}, "unsupported_version": {"version": 2}, "unsupported_capability": {"capability": "browser_page"},
            "unsupported_paging": {"options": catalog["options"] | {"pagination": "cursor"}}, "unsupported_option": {"options": {"render": True}},
            "no_scope": {"scope": []}, "invalid_job": {"engine": "scrapy"}}
        before = on_disk(tmp / "p" / "output")
        for reason, change in bad.items():
            r = b.run(catalog | change, grant=grant)
            equal(f"{next(iter(change))}: {dump(next(iter(change.values())))[:40]}", (r.stop, r.requests, r.run), (reason, 0, None))
        for change in ({"limits": {"requests": 0}}, {"limits": {"requests": True}}, {"limits": {"spend": -1}}, {"seeds": []}, {"expected": {}}, {"revisit": "daily"}, {"project": ""}):
            equal(f"invalid: {dump(change)}", b.run(catalog | change, grant=grant).stop, "invalid_job")
        equal("a grant without a scope", b.run(catalog, grant=Grant(())).stop, "no_scope")
        equal("a paid connector without a price", b.run(search_job(url), FixtureSearch(), Grant((url,), spend=1)).stop, "missing_cost")
        equal("nothing was sent", len(s.hits), 0)
        equal("nothing was stored", on_disk(tmp / "p" / "output"), before)


# ---------------------------------------------------------------- money

@test("#14 a paid job: no grant, an explicit zero, the smaller of two limits, a confirmation")
def _(tmp):
    with Sites(api=lambda n, p: Reply(body=found("https://m.example/a", "https://m.example/b"), headers=JSON)) as s:
        url = s.url["api"] + "/search"
        b = Bench(tmp)
        r = b.run(search_job(url, spend=5), FixtureSearch(), Grant((url,), cost_per_request=1))
        equal("its own ceiling is no grant", (r.stop, r.pending, s.count("api")), ("needs_confirmation", 1, 0))
        for name, job, grant in (("zero in the job", 0, 5), ("zero in the grant", 5, 0)):
            r = b.run(search_job(url, spend=job), FixtureSearch(), Grant((url,), spend=grant, cost_per_request=1))
            equal(name, (r.stop, r.pending, s.count("api")), ("spend_limit", 1, 0))
        r = b.run(search_job(url, spend=0), FixtureSearch(), Grant((url,), cost_per_request=1))
        equal("zero in the job and no grant", (r.stop, s.count("api")), ("spend_limit", 0))
        urls = [f"{url}/{i}" for i in range(5)]
        for name, job, grant in (("the grant is smaller", 9, 0.3), ("the job is smaller", 0.3, 9)):
            s.clear()
            r = b.run(search_job(url, spend=job) | {"seeds": urls}, FixtureSearch(), Grant((url,), spend=grant, cost_per_request=0.1))
            equal(name, (s.count("api"), r.spent, r.pending, r.stop), (3, 0.3, 2, "spend_limit"))
        s.clear()
        code, _text = cli(tmp, "confirm", "cost", "--project", "demo", "--job", "search", "--credential", "fixture-search", "main", "--ceiling", "2", "--hours", "1")
        equal("a confirmation from a pipe is refused", code, 2)
        equal("and changes nothing", b.run(search_job(url, spend=5), FixtureSearch(), Grant((url,), cost_per_request=1)).stop, "needs_confirmation")
        cost = ("confirm", "cost", "--project", "demo", "--credential", "fixture-search", "main", "--ceiling", "2", "--hours", "1", "--job")
        equal("typed no", cli(tmp, *cost, "search", typed="no\n")[0], 1)
        equal("typed for another job", cli(tmp, *cost, "other", typed="yes\n")[0], 0)
        equal("still nothing for this one", b.run(search_job(url, spend=5), FixtureSearch(), Grant((url,), cost_per_request=1)).stop, "needs_confirmation")
        equal("typed yes", cli(tmp, *cost, "search", typed="yes\n")[0], 0)
        r = b.run(search_job(url, spend=5) | {"seeds": urls}, FixtureSearch(), Grant((url,), cost_per_request=1))
        equal("the confirmed ceiling holds", (s.count("api"), r.spent, r.stop), (2, 2.0, "spend_limit"))
        equal("another credential is another budget", b.run(search_job(url, spend=5), FixtureSearch(alias="second"), Grant((url,), cost_per_request=1)).stop, "needs_confirmation")
        late = FakeClock(time.time() + 3700)
        r = Bench(tmp, "late", clock=late).run(search_job(url, spend=5), FixtureSearch(), Grant((url,), cost_per_request=1))
        equal("it expires", r.stop, "needs_confirmation")


@test("A login needs a confirmation for this site and this account")
def _(tmp):
    with Sites(shop=ok) as s:
        b, c = Bench(tmp), FixtureWeb()
        c.login = ("shop.example", "synthetic-account")
        job = web_job(pages(s, "shop", 2))
        equal("without one", (b.run(job, c).stop, s.count("shop")), ("needs_confirmation", 0))
        equal("for another account", cli(tmp, "confirm", "login", "--site", "shop.example", "--account", "other", typed="yes\n")[0], 0)
        equal("still not", (b.run(job, c).stop, s.count("shop")), ("needs_confirmation", 0))
        equal("for this one", cli(tmp, "confirm", "login", "--site", "shop.example", "--account", "synthetic-account", typed="yes\n")[0], 0)
        equal("now it runs", (b.run(job, c).outcomes, s.count("shop")), ({"ok": 2}, 2))
        check("the account is not stored in the clear", "synthetic-account" not in on_disk(tmp))


@test("#23 one request and one paid unit left: a race has one winner")
def _(tmp):
    b = Bench(tmp)
    for number in range(20):
        run = f"r{number}"
        b.storage.ledger.open_run(run, "j", 0.0, {}, {})
        group = credential_group("p", run)
        policy = Policy(state=b.state, ledger=b.storage.ledger, run=run, job="j", limits={"requests": 1 if number % 2 else 9, "pages": 9, "spend": 1_000_000},
                        scope=Scope(["http://x.example/"]), tuning=Tuning(delay=0.0, per_group=9, overall=9), clock=b.clock)
        barrier, got = threading.Barrier(4), []

        def go():
            barrier.wait()
            got.append(policy.check(group, "http://x.example/", target=None, cost=1_000_000))
        threads = [threading.Thread(target=go) for _ in range(4)]
        [t.start() for t in threads], [t.join() for t in threads]
        policy.close()
        if [isinstance(g, Permit) for g in got].count(True) != 1 or b.storage.ledger.run(run)["spent"] != 1_000_000:
            check(f"round {number}", False, got)
            return
    check("20 rounds with four threads: always one permit and one unit spent", True)


@test("#23 a crash after a paid send: no replay until the operator confirms again")
def _(tmp):
    with Sites(api=lambda n, p: Reply(body=found("https://m.example/a", "https://m.example/b"), headers=JSON)) as s:
        url = s.url["api"] + "/search"
        job, grant = search_job(url, spend=5), Grant((url,), spend=5, cost_per_request=1)
        check("killed", killed(child(tmp, job, connector="FixtureSearch", kill="sent", grant={"spend": 5, "cost_per_request": 1})))
        equal("one paid request arrived", s.count("api"), 1)
        b = Bench(tmp)
        r = b.run(job, FixtureSearch(), grant, resume=last_run(tmp))
        equal("resumed", (r.stop, r.pending, r.spent, s.count("api")), ("billing_uncertain", 1, 1.0, 1))
        equal("a fresh run", (b.run(job, FixtureSearch(), grant).stop, s.count("api")), ("billing_uncertain", 1))
        cli(tmp, "confirm", "cost", "--project", "demo", "--job", "search", "--credential", "fixture-search", "main", "--ceiling", "5", "--hours", "1", typed="yes\n")
        equal("after a new confirmation", (b.run(job, FixtureSearch(), grant).outcomes, s.count("api")), ({"ok": 1}, 2))


@test("#23 a paid request that is redirected, dropped or answered with an error is not sent again")
def _(tmp):
    with Sites(other=ok) as s:
        s.add("moved", lambda n, p: Reply(302, headers={"Location": s.url["other"] + "/search"}))
        s.add("near", lambda n, p: Reply(302, headers={"Location": "/search2"}))
        s.add("dead", lambda n, p: Reply(drop=True))
        s.add("ill", lambda n, p: Reply(500))
        s.add("none", lambda n, p: Reply(404))
        expect = {"moved": ("not_verifiable", "provider_redirect", "drained"), "near": ("not_verifiable", "provider_redirect", "drained"),
                  "dead": ("failed", "billing_uncertain", "billing_uncertain"), "ill": ("failed", "billing_uncertain", "billing_uncertain"),
                  "none": ("failed", "client_error", "drained")}
        for name, (outcome, reason, stop) in expect.items():
            b, url = Bench(tmp, name, name + "s"), s.url[name] + "/search"
            r = b.run(search_job(url), FixtureSearch(key="synthetic-key-123"), Grant((url, s.url["other"] + "/"), spend=9, cost_per_request=1))
            t = b.records("target")[-1]
            equal(name, (t["outcome"], t["reason"], r.stop, s.count(name), r.spent), (outcome, reason, stop, 1, 1.0))
        equal("the other port heard nothing", s.count("other"), 0)
        check("the key went to the providers only", all("synthetic-key-123" in dump(h.headers) for h in s.hits))
        check("and is nowhere on the disk", "synthetic-key-123" not in on_disk(tmp))


# ---------------------------------------------------------------- opt-outs and deletion

@test("#15 an opted-out target and an opted-out item; then forget")
def _(tmp):
    with Sites(shop=lambda n, p: Reply(body=listing(["/list/mina", "/list/jo", "/list/ada"], '<li data-id="bea" data-title="Bea"></li><li data-id="cy" data-title="Cy"></li>')) if p.startswith("/list?") or p == "/list" else Reply(body=detail(p.rsplit("/", 1)[1]))) as s:
        b, url = Bench(tmp), s.url["shop"] + "/list"
        job = web_job(url, [url], revisit="every_run", detail_links="article a[href]", rows=True)
        r = b.run(job, optout=OptOut(["mina", "@Bea"]))
        equal("requested", sorted(s.paths("shop")), ["/list", "/list/ada", "/list/jo"])
        equal("written", b.titles(), ["Cy", "ada", "jo"])
        equal("counted", (r.outcomes, last(b)["list"]["observed"]["opted_out"]), ({"ok": 3, "opted_out": 1}, 2))
        check("no trace of either", not re.search(r"mina|\bbea\b", on_disk(tmp), re.I))
        opted = b.run(web_job(s.url["shop"] + "/list/mina", [url], job="direct"), optout=OptOut(["mina"]))
        equal("as a seed", (opted.requests, opted.outcomes), (0, {"opted_out": 1}))

        b.run(web_job(s.url["shop"] + "/list?again=1", [url], job="job", revisit="every_run", rows=True), optout=OptOut(["mina", "bea"]))
        shared = b.state.group("site:" + s.url["shop"][7:])
        shared.local_until = 4e9
        b.state.save(site_group(url), shared)
        jo, cy = (next(i["key"] for i in b.everything("item") if i["data"]["title"] == t) for t in ("jo", "Cy"))
        counts = forget("jo", b.storage, b.state)
        equal("forget jo", (counts["items"], counts["targets"]), (1, 1))
        check("the name and its page are gone", not re.search(r"list/jo|\"jo\"", on_disk(tmp)))
        check("so is its key", jo not in on_disk(tmp / "p" / "output") and not b.storage.ledger.has_item(jo))
        equal("the others stay", b.titles(), ["Cy", "ada"])
        check("with both sources of Cy", {r["source"] for r in b.everything() if r["type"] in {"item", "source"} and r["key"] == cy} >= {b.records("target", r)[0]["key"]})
        equal("an unrelated rest stays", b.state.group("site:" + s.url["shop"][7:]).local_until, 4e9)
        forget("cy", b.storage, b.state)
        equal("ledger rows", [b.storage.ledger._one(f"SELECT COUNT(*) FROM {t}")[0] for t in ("items", "sources")], [1, 1])


@test("#25 a deleted item does not come back when a crashed run is reconciled")
def _(tmp):
    with Sites(shop=lambda n, p: Reply(body=detail(p[1:]))) as s:
        job = web_job([f"{s.url['shop']}/{x}" for x in ("ada", "jo", "cy", "bo")])
        check("killed", killed(child(tmp, job, kill="settle:2", tuning={"per_group": 1})))
        b = Bench(tmp)
        equal("jo is in the output and not yet in the ledger", (b.titles(), b.storage.ledger._one("SELECT COUNT(*) FROM items")[0]), (["ada", "jo"], 1))
        s.clear()
        r = b.run(job, optout=OptOut(["jo"]), resume=last_run(tmp))
        equal("jo is not requested or registered again", (sorted(s.paths("shop")), b.storage.ledger._one("SELECT COUNT(*) FROM items")[0]), (["/bo", "/cy"], 3))
        forget("jo", b.storage, b.state)
        equal("after forget", b.titles(), ["ada", "bo", "cy"])
        r = b.run(job, optout=OptOut(["jo"]))
        equal("the next run", (r.requests, r.outcomes, b.titles()), (0, {"opted_out": 1}, ["ada", "bo", "cy"]))


# ---------------------------------------------------------------- secrets and identities

@test("#16 a secret in a URL, a page, an error and a callback; identities across engines and projects")
def _(tmp):
    secret = "s3cr3t/Tok+en=="
    from urllib.parse import quote
    q = quote(secret, safe="")

    def shop(n, path):
        if path.startswith("/list?"):
            token = path.split("=", 1)[1]
            return Reply(body=listing([f"/a?token={token}", f"/b?token={token}", f"/boom?token={token}"]))
        return Reply(body=detail(f"{path.split('?')[0]} echoes {secret}"))

    class Loud(FixtureWeb):
        def parse(self, job, target, answer):
            if "/boom" in answer.url:
                raise ValueError(f"cannot read {answer.url} with {secret}")
            yield from super().parse(job, target, answer)
    with Sites(shop=shop) as s:
        import io
        import logging
        heard = io.StringIO()
        handler = logging.StreamHandler(heard)
        logging.getLogger("gunsmith_core").addHandler(handler)
        logging.getLogger("gunsmith_core").setLevel("DEBUG")
        b = Bench(tmp)
        job = web_job(f"{s.url['shop']}/list?token={q}", revisit="every_run", detail_links="article a[href]")
        r = b.run(job, Loud({"site": secret}))
        equal("outcomes", r.outcomes, {"ok": 3, "failed": 1})
        equal("the site did get it", all(q in p for p in s.paths("shop")), True)
        written = on_disk(tmp) + heard.getvalue() + dump(r.__dict__)
        forms = {"plain": secret, "encoded": q, "lower-case": q.lower(), "json": json.dumps(secret)[1:-1], "part": "s3cr3t"}
        equal("found in files, log or report", [name for name, form in forms.items() if form in written], [])
        check("the failure is still explained", "__secret.site__" in heard.getvalue(), heard.getvalue())
        ledger = (tmp / "p" / "ledger.sqlite").read_bytes() + (tmp / "p" / "ledger.sqlite-wal").read_bytes()
        check("the ledger holds no URL", b"http" not in ledger and b"127.0.0.1" not in ledger)

        keys = lambda bench: {i["data"]["title"].split()[0]: i["key"] for i in bench.everything("item")}
        other = Bench(tmp, "q")
        other.run(web_job(f"{s.url['shop']}/list?token=another-Tok3n", revisit="every_run", detail_links="article a[href]"), OtherEngine({"site": "another-Tok3n"}))
        check("another engine and a renewed secret give the same keys", keys(b).items() <= keys(other).items() and set(keys(b)) == {"/a", "/b"}, (keys(b), keys(other)))
        equal("references hold the placeholder", {x["url"].split("=")[1] for x in b.storage.references().values()}, {"__secret.site__"})
    a, c = Bench(tmp, "one"), Bench(tmp, "two")
    with Sites(shop=ok) as s:
        a.run(web_job(pages(s, "shop", 1), project="one"))
        c.run(web_job(pages(s, "shop", 1), project="two"))
        check("two projects never share a key", {i["key"] for i in a.everything("item")}.isdisjoint(i["key"] for i in c.everything("item")))
    f = FixtureSearch()
    t = Target("http://api.example/s", params={})
    equal("the same credential is one budget for every project and engine", f.limit_group(t), FixtureSearch(key="rotated-key-value").limit_group(t))
    check("another credential is another budget", f.limit_group(t) != FixtureSearch(alias="second").limit_group(t))


@test("#16 a stored reference needs its secret again")
def _(tmp):
    with Sites(shop=lambda n, p: Reply(body=listing(["/a?token=Tok3n-value", "/b"])) if p == "/list" else ok(n, p)) as s:
        job = web_job(s.url["shop"] + "/list", revisit="every_run", detail_links="article a[href]")
        b = Bench(tmp)
        b.run(job | {"limits": {"requests": 1}}, FixtureWeb({"site": "Tok3n-value"}))
        s.clear()
        r = b.run(web_job(s.url["shop"] + "/b", job="job"), FixtureWeb())
        equal("without it that page waits", (sorted(s.paths("shop")), r.pending, last(b)["a?token=__secret.site__"]["reason"]), (["/b"], 1, "secret_required"))
        s.clear()
        r = b.run(web_job(s.url["shop"] + "/b", job="job"), FixtureWeb({"site": "Tok3n-value"}))
        equal("with it, it is fetched", s.paths("shop"), ["/a?token=Tok3n-value"])


# ---------------------------------------------------------------- bot checks

PASSIVE = "<html><head><title>Just a moment...</title></head><body>Checking your browser</body></html>"
INTERACTIVE = '<html><head><title>Verify</title></head><body><div class="g-recaptcha"></div></body></html>'


@test("#17 a check page as 200, 403 and 503, and ordinary pages that mention one")
def _(tmp):
    for body, kind in ((PASSIVE, "passive"), (INTERACTIVE, "interactive")):
        for status in (200, 403, 503):
            with Sites(gate=lambda n, p: Reply(status, body), free=ok) as s:
                b = Bench(tmp, f"{kind}{status}", f"{kind}{status}s")
                r = b.run(web_job(pages(s, "gate", 10) + pages(s, "free", 3)))
                n = s.count("gate")
                blocked = [t for t in b.records("target") if t["outcome"] == "blocked"]
                equal(f"{kind}, {status}: outcomes", (r.outcomes, r.pending, n <= 2), ({"ok": 3, "blocked": n}, 10 - n, True))
                equal("reason", {t["reason"] for t in blocked}, {f"bot_check_{kind}"})
                listed = b.state.checks()
                equal("listed once for the operator", [(c.kind, c.state, c.waiting) for c in listed], [(kind, "open", 10)])
    with Sites(gate=lambda n, p: Reply(200, detail("looks fine"), {"cf-mitigated": "challenge", "Retry-After": "9000"})) as s:
        clock = FakeClock()
        b = Bench(tmp, "header", "headers", clock=clock)
        b.run(web_job(pages(s, "gate", 5)))
        equal("a header is enough, even with content", b.state.checks()[0].kind, "passive")
        equal("and the site's own wait is kept", round(b.group(s, "gate").provider_until - clock.now), 9000)
    ordinary = {"/form": detail("Contact", '<form><div class="g-recaptcha"></div></form>'), "/article": detail("How a rate limit works", "<p>Too many requests? Checking your browser helps.</p>"),
                "/books": detail("Accounting books", '<a href="/login">Sign in</a>'), "/notice": detail("Shop", "<footer>protected by reCAPTCHA</footer>")}
    with Sites(shop=lambda n, p: Reply(body=ordinary[p])) as s:
        b = Bench(tmp, "ordinary", "ordinarys")
        r = b.run(web_job([s.url["shop"] + p for p in ordinary]))
        equal("ordinary pages", (r.outcomes, b.state.checks(), b.group(s, "shop").batch), ({"ok": 4}, [], 0))


@test("#17 release: a passive check gets one probe, an interactive one gets nothing")
def _(tmp):
    for body, kind, expected in ((PASSIVE, "passive", 1), (INTERACTIVE, "interactive", 0)):
        with Sites(gate=lambda n, p: Reply(200, body)) as s:
            b, name = Bench(tmp, kind + "-project", kind), s.url["gate"][7:]
            job = web_job(pages(s, "gate", 6))
            b.run(job)
            s.clear()
            b.run(job, tuning=Tuning(delay=0.0, max_wait=0.0))
            equal(f"{kind}: during the rest", s.count("gate"), 0)
            equal("release", cli(tmp, "release", name, typed="yes\n", state=kind)[0], 0)
            b.run(job)
            equal("requests after it", s.count("gate"), expected)
    with Sites(gate=lambda n, p: Reply(200, PASSIVE) if n == 1 else ok(n, p)) as s:
        b = Bench(tmp, "well-project", "well", per_group=1)
        job = web_job(pages(s, "gate", 6))
        b.run(job)
        cli(tmp, "release", s.url["gate"][7:], typed="yes\n", state="well")
        equal("a passive check that went away", (b.run(job).outcomes, b.state.checks()), ({"ok": 6}, []))


@test("#18 the question and its answers")
def _(tmp):
    with Sites(gate=lambda n, p: Reply(200, INTERACTIVE)) as s:
        b, name = Bench(tmp), s.url["gate"][7:]
        job = web_job(pages(s, "gate", 6))
        b.run(job)
        first = s.count("gate")
        code, text = cli(tmp, "bot-check", "list")
        number = str(b.state.checks()[0].id)
        equal("list needs no terminal", (code, text.strip().split("\t")), (0, [name, number, "interactive", "6 waiting", "unanswered", "status 200; verification screen; mentions recaptcha"]))
        before = b.state.checks()
        equal("a piped yes", (cli(tmp, "bot-check", "approve", name)[0], b.state.checks() == before), (2, True))
        equal("a piped decline", (cli(tmp, "bot-check", "decline", name)[0], b.state.checks() == before), (2, True))
        equal("a typed no to the question", (cli(tmp, "bot-check", "approve", name, typed="no\n")[0], b.state.checks() == before), (1, True))
        equal("silence", (cli(tmp, "bot-check", "approve", name, typed="\n")[0], b.state.checks() == before), (1, True))
        b.run(job)
        equal("without an answer nothing is sent", s.count("gate"), first)
        cli(tmp, "bot-check", "decline", name, typed="", state="state")
        equal("declined", (b.state.checks()[0].state, b.run(job).requests), ("declined", 0))
        code, text = cli(tmp, "bot-check", "approve", name, typed="yes\n")
        check("the question names the site and the number of pages", f"{name} shows a bot check; 6 pages are waiting. Pass it?" in text, text)
        equal("approved, and still nothing is sent", (b.state.checks()[0].state, b.run(job).requests), ("approved", 0))
        check("the operator is told why", "no pass step is available yet" in cli(tmp, "bot-check", "list")[1])
        cli(tmp, "release", name, typed="yes\n")
        equal("release adds no consent", (b.run(job).requests, s.count("gate")), (0, first))


@test("#18 a made-up pass step is called once per approval, and a second check asks again")
def _(tmp):
    gate = {"up": True}
    with Sites(gate=lambda n, p: Reply(200, INTERACTIVE) if gate["up"] else ok(n, p)) as s:
        b, name = Bench(tmp, drop_rest=0.2), s.url["gate"][7:]
        job, calls = web_job(pages(s, "gate", 6)), []

        class Passing(FixtureWeb):
            def pass_step(self, label):
                calls.append(label)
                return True
        b.run(job, Passing())
        equal("not without an answer", calls, [])
        cli(tmp, "bot-check", "approve", name, typed="yes\n")
        with b.state._lock:
            b.state._db.execute("UPDATE checks SET version='0.0.9'")
        n = s.count("gate")
        b.run(job, Passing())
        equal("an answer given to another version is not used", (calls, s.count("gate")), ([], n))
        cli(tmp, "bot-check", "approve", name, typed="yes\n")
        r = b.run(job, Passing())
        equal("one call, one request, and the check is back", (calls, s.count("gate") - n, b.state.checks()[0].state), ([name], 1, "open"))
        b.run(job, Passing())
        equal("the used approval does not work again", (calls, s.count("gate") - n), ([name], 1))
        cli(tmp, "bot-check", "approve", name, typed="yes\n")
        gate["up"] = False
        r = b.run(job, Passing())
        equal("a second approval, and this time the site answers", (len(calls), r.outcomes, b.state.checks()), (2, {"ok": 6}, []))

        class Failing(FixtureWeb):
            def pass_step(self, label):
                calls.append("failed")
                raise RuntimeError("no")
        gate["up"] = True
        b2 = Bench(tmp, "q", "s2")
        b2.run(job, Failing())
        cli(tmp, "bot-check", "approve", name, typed="yes\n", state="s2")
        n = s.count("gate")
        [b2.run(job, Failing()) for _ in range(2)]
        equal("a failed step uses the approval up and sends nothing", (calls.count("failed"), s.count("gate") - n), (1, 0))


@test("#18 with a terminal the run asks when the other sites are done")
def _(tmp):
    import pty
    with Sites(gate=lambda n, p: Reply(200, INTERACTIVE), free=lambda n, p: Reply(body=detail(p), delay=0.05)) as s:
        for typed, state in (("no\n", "declined"), ("yes\n", "approved"), ("maybe\n", "open")):
            setup = {"root": str(tmp / state), "state": str(tmp / (state + "s")), "job": web_job(pages(s, "gate", 4) + pages(s, "free", 4)), "ask": True}
            ours, theirs = pty.openpty()
            process = subprocess.Popen(command("child", json.dumps(setup)), stdin=theirs, stdout=subprocess.PIPE, text=True)
            os.write(ours, typed.encode())
            out, _ = process.communicate(timeout=30)
            os.close(ours), os.close(theirs)
            question, report = out.split("[yes/no] ")
            check(f"asked, answered {typed.strip()}", "shows a bot check; 4 pages are waiting. Pass it?" in question, out)
            equal("the other site was done, nothing more was sent", (json.loads(report)["outcomes"]["ok"], SharedState(tmp / (state + "s")).checks()[0].state), (4, state))


@test("#18 no public function records an answer")
def _(tmp):
    import gunsmith_core
    names = [m.name for m in pkgutil.walk_packages(gunsmith_core.__path__, "gunsmith_core.") if not m.name.split(".")[-1].startswith("_")]
    suspicious = []
    for name in names:
        if name.endswith("web_scrapling") and os.environ["CORE_LANE"] == "base":
            continue                                    # checked in the web lane
        module = importlib.import_module(name)
        for label, thing in vars(module).items():
            if label.startswith("_") or getattr(thing, "__module__", None) != name:
                continue
            functions = [(label, thing)] if inspect.isfunction(thing) else [(f"{label}.{n}", f) for n, f in vars(thing).items() if inspect.isfunction(f) and not n.startswith("_")] if inspect.isclass(thing) else []
            for path, function in functions:
                source = inspect.getsource(function)
                if re.search(r"'approved'|INTO confirmations|local_until=0", source) and not re.search(r"SET state='used' WHERE id=\? AND state='approved'", source):
                    suspicious.append(f"{name}.{path}")
    check(f"{len(names)} public modules looked at", len(names) >= 14, names)
    equal("public writers of an approval, a confirmation or a release", suspicious, [])
    b = Bench(tmp)
    b.state.open_check(LimitGroup("site:x", "x"), "interactive", 0.0)
    code = ("import sys; from gunsmith_core import _operator as o; from gunsmith_core.state import SharedState\n"
            "s, refused = SharedState(sys.argv[1]), 0\n"
            "for call in (lambda: o.decide(s, s.checks()[0], True, 0.0), lambda: o.decide(s, s.checks()[0], False, 0.0), lambda: o.ask(s, s.checks()[0], 0.0),\n"
            "             lambda: o.confirm_login(s, 'x', 'y', 0.0), lambda: o.confirm_cost(s, 'p', 'j', 'g', 1, 9e9, '', 0.0), lambda: o.release(s, 'site:x', 'x')):\n"
            "    try: call()\n"
            "    except o.NeedsTerminal: refused += 1\n"
            "print(refused)")
    done = subprocess.run(command("probe", code, str(tmp / "state")), input="yes\n" * 6, capture_output=True, text=True)
    equal("the private ones refuse a pipe that says yes", (done.stdout.strip(), b.state.checks()[0].state, b.state.login_confirmed("x", "y")), ("6", "open", False))


# ---------------------------------------------------------------- robots

@test("#13 robots: off by default; on, one shared lookup (parsed outcomes are injected)")
def _(tmp):
    robots = "User-agent: *\nDisallow: /private\n\nUser-agent: Gunsmith\nDisallow: /\n"
    with Sites(shop=lambda n, p: Reply(body=robots, headers={"Content-Type": "text/plain"}) if p == "/robots.txt" else Reply(body=detail(p), delay=0.02)) as s:
        seeds = pages(s, "shop", 6) + [s.url["shop"] + "/private/1"]
        for number, more in enumerate(({}, {"robots_txt_obey": False})):
            b = Bench(tmp, f"off{number}")
            r = b.run(web_job(seeds), robots_parser=star, **more)
            equal(f"{more or 'omitted'}", (s.count("shop", "/robots.txt"), r.outcomes, b.records("header")[0]["robots_txt_obey"]), (0, {"ok": 7}, False))
        s.clear()
        b = Bench(tmp, "on")
        r = b.run(web_job(seeds), robots_txt_obey=True, robots_parser=star)
        equal("on: one lookup, before any page", (s.count("shop", "/robots.txt"), s.paths("shop")[0]), (1, "/robots.txt"))
        equal("the closed page is not requested", (s.count("shop", "/private/1"), r.outcomes), (0, {"ok": 6, "not_verifiable": 1}))
        t = last(b)["private/1"]
        equal("and says so", (t["outcome"], t["reason"], t["attempted"]), ("not_verifiable", "robots_disallowed", False))
        equal("a lookup is a request, not a page", (r.requests, r.pages), (7, 6))
        other = "User-agent: *\nDisallow:\n\nUser-agent: Gunsmith\nDisallow: /\n"
    with Sites(shop=lambda n, p: Reply(body=other) if p == "/robots.txt" else ok(n, p)) as s:
        equal("a rule for a named group does not count", Bench(tmp, "named").run(web_job(pages(s, "shop", 3)), robots_txt_obey=True, robots_parser=star).outcomes, {"ok": 3})


@test("#13 robots: the slowest interval wins")
def _(tmp):
    with Sites(shop=lambda n, p: Reply(body="User-agent: *\nCrawl-delay: 3\nRequest-rate: 2/10\n") if p == "/robots.txt" else ok(n, p)) as s:
        for delay, expected in ((1.0, 5.0), (8.0, 8.0)):
            clock = FakeClock()
            b = Bench(tmp, f"d{delay}", f"d{delay}s", clock=clock, delay=delay, per_group=1)
            b.run(web_job(pages(s, "shop", 4)), robots_txt_obey=True, robots_parser=star)
            equal(f"core delay {delay}: seconds between the lookup and the pages", clock.slept, [expected] * 4)


@test("#13 robots: answers that settle it and answers that do not")
def _(tmp):
    good = Reply(body="User-agent: *\nDisallow: /private\n")
    shut = Reply(body="User-agent: *\nDisallow: /\n")
    cases = {
        "404: allowed": (lambda n: Reply(404), {"ok": 3}, 1, None),
        "403: allowed": (lambda n: Reply(403), {"ok": 3}, 1, None),
        "500 for ever": (lambda n: Reply(500), {"not_verifiable": 3}, 3, "robots_unreachable"),
        "500 twice, then rules": (lambda n: Reply(500) if n <= 2 else good, {"ok": 3}, 3, None),
        "no answer": (lambda n: Reply(drop=True), {"not_verifiable": 3}, 3, "robots_unknown"),
        "unreadable": (lambda n: Reply(body="GARBAGE"), {"not_verifiable": 3}, 1, "robots_unknown"),
        "redirect out of scope": (lambda n: Reply(302, headers={"Location": "http://127.0.0.1:9/robots.txt"}), {"not_verifiable": 3}, 1, "robots_unknown"),
        "429, then allowed": (lambda n: Reply(429, headers={"Retry-After": "1"}) if n == 1 else good, {"ok": 3}, 2, None),
        "503, then closed": (lambda n: Reply(503, headers={"Retry-After": "1"}) if n == 1 else shut, {"not_verifiable": 3}, 2, "robots_disallowed")}
    for number, (name, (robots, outcomes, lookups, reason)) in enumerate(cases.items()):
        count = {"n": 0}

        def shop(n, p):
            if p != "/robots.txt":
                return ok(n, p)
            count["n"] += 1
            return robots(count["n"])
        with Sites(shop=shop) as s:
            b = Bench(tmp, f"c{number}", f"s{number}")
            r = b.run(web_job(pages(s, "shop", 3)), robots_txt_obey=True, robots_parser=star)
            equal(name, (r.outcomes, s.count("shop", "/robots.txt")), (outcomes, lookups))
            equal("  pages requested", len(s.hits) - lookups, outcomes.get("ok", 0))
            if reason:
                equal("  reason", {(t["reason"], t["attempted"]) for t in b.records("target")}, {(reason, False)})
            equal("  no absence, no block streak", ("absent" in r.outcomes, b.group(s, "shop").block_streak), (False, 0))
            if "429" in name:
                g = b.group(s, "shop")
                equal("  the good lookup cleared its own rest", (g.policy_strikes, g.needs_probe), (0, False))


@test("#13 robots: a refused lookup keeps its pages waiting, over a restart too")
def _(tmp):
    with Sites(shop=lambda n, p: Reply(429, headers={"Retry-After": "3000"}) if n == 1 else Reply(body="User-agent: *\nDisallow: /2\n") if p == "/robots.txt" else ok(n, p)) as s:
        clock = FakeClock()
        job = web_job(pages(s, "shop", 4))
        b = Bench(tmp, clock=clock)
        r = b.run(job, robots_txt_obey=True, robots_parser=star)
        equal("one lookup, no page", (s.paths("shop"), r.pending, r.outcomes), (["/robots.txt"], 4, {}))
        equal("why they wait", {(t["outcome"], t["state"], t["reason"], t["attempted"]) for t in b.records("target")}, {(None, "pending", "robots_unsettled", False)})
        run = r.run
        b.close()
        b = Bench(tmp, clock=clock)
        b.run(job, robots_parser=star, resume=run)
        equal("a restart inside the rest sends nothing", s.count("shop"), 1)
        clock.now += 3001
        b = Bench(tmp, clock=clock)
        r = b.run(job, robots_parser=star, resume=run)
        equal("after it the lookup comes first; the setting was kept", (s.paths("shop")[1], sorted(s.paths("shop")[2:])), ("/robots.txt", ["/0", "/1", "/3"]))
        equal("outcomes", r.outcomes, {"ok": 3, "not_verifiable": 1})
    with Sites(shop=lambda n, p: Reply(200, INTERACTIVE) if p == "/robots.txt" else ok(n, p)) as s:
        b = Bench(tmp, "gate", "gates")
        r = b.run(web_job(pages(s, "shop", 3)), robots_txt_obey=True, robots_parser=star)
        equal("a bot check on the lookup stops the site", (s.count("shop"), r.pending, r.outcomes, b.state.checks()[0].kind), (1, 3, {}, "interactive"))


# ---------------------------------------------------------------- evidence

@test("#25 every target says what happened, even with no items")
def _(tmp):
    def shop(n, p):
        return {"/empty": Reply(body=listing([])), "/other": Reply(body="<html><p>something else</p></html>"), "/gone": Reply(404), "/shut": Reply(403),
                "/fields": Reply(body=listing([], '<li data-id="1" data-title="a"></li><li data-id="2"></li>')), "/type": Reply(body="%PDF", headers={"Content-Type": "application/pdf"}),
                "/two": Reply(body=listing([], '<li data-id="3" data-title="c"></li><li data-id="4" data-title="d"></li>')), "/boom": Reply(body=listing([], '<li data-id="5" data-title="e"></li>'))}[p]

    class Odd(FixtureWeb):
        def parse(self, job, target, answer):
            yield from super().parse(job, target, answer)
            if answer.url.endswith("/boom"):
                raise KeyError("synthetic")
    with Sites(shop=shop) as s:
        def one(path, name, connector=None, **expected):
            b = Bench(tmp, name)
            b.run(web_job(s.url["shop"] + path, expected=expected, rows=True), connector or Odd())
            t = b.records("target")[-1]
            return t, b
        rows = {
            "verified empty": (one("/empty", "a", empty_ok=True), ("ok", "verified_empty", 0)), "empty, not allowed": (one("/empty", "b"), ("not_verifiable", "empty_result", 0)),
            "not the list": (one("/other", "c", empty_ok=True), ("not_verifiable", "empty_result", 0)), "absent": (one("/gone", "d"), ("absent", "not_found", 0)),
            "blocked": (one("/shut", "e"), ("blocked", "refused", 0)), "right count, a field missing": (one("/fields", "f", count=2), ("not_verifiable", "missing_field", 2)),
            "right count and fields": (one("/two", "g", count=2), ("ok", None, 2)), "wrong count": (one("/two", "h", count=3), ("not_verifiable", "count_mismatch", 2)),
            "another content type": (one("/type", "i"), ("not_verifiable", "unexpected_content_type", 0)), "an error after one item": (one("/boom", "j"), ("failed", "callback_error", 1))}
        for name, ((t, b), expected) in rows.items():
            equal(name, (t["outcome"], t["reason"], t["observed"]["count"]), expected)
        t, b = rows["right count, a field missing"][0]
        equal("which field, and how many rows have it", (t["evidence"]["missing"], t["observed"]["fields"], len(b.records("item"))), (["title"], {"title": 1}, 1))
        t, b = rows["an error after one item"][0]
        equal("the item before the error is kept, the page is not finished", (len(b.records("item")), t["remaining"], b.storage.ledger._one("SELECT completed FROM targets")[0]), (1, "retry", 0))
        b = Bench(tmp, "k")
        b.run(web_job(pages(s, "shop", 3), limits={"requests": 1}) | {"seeds": [s.url["shop"] + x for x in ("/two", "/empty", "/gone")]}, Odd())
        equal("never sent", [(t["outcome"], t["state"], t["reason"], t["attempted"], t["remaining"]) for t in b.records("target")][1:], [(None, "pending", "request_limit", False, "first_send")] * 2)

        fields = {"type", "run", "key", "job", "job_version", "role", "source", "attempted", "expected", "observed", "evidence", "outcome", "state", "reason", "remaining", "at"}
        every = [t for (t, _), _ in rows.values()] + b.records("target")
        equal("all records have the same fields", {frozenset(t) for t in every}, {frozenset(fields)})
        # A synthetic Consumer result: what its reader needs to tell these cases apart must be derivable.
        projection = {"target_url": lambda t: t["source"]["url"], "execution.executed": lambda t: t["attempted"], "items": lambda t: t["observed"]["count"],
                  "field_coverage": lambda t: t["observed"]["fields"], "verification.expected_row_count": lambda t: t["expected"]["count"],
                  "verification.actual_row_count": lambda t: t["observed"]["rows"], "absences.absence_source": lambda t: t["evidence"].get("source"),
                  "boundary_signals.signal": lambda t: t["reason"] if t["outcome"] == "blocked" else None}
        seen = {name: {k: f(t) for k, f in projection.items()} for name, ((t, _), _) in rows.items()}
        equal("Consumer: absence", (seen["absent"]["absences.absence_source"], seen["blocked"]["absences.absence_source"], seen["verified empty"]["absences.absence_source"]), ("target_absent", None, None))
        equal("Consumer: boundary", (seen["blocked"]["boundary_signals.signal"], seen["absent"]["boundary_signals.signal"]), ("refused", None))
        equal("Consumer: field coverage of a partial page", (seen["right count, a field missing"]["field_coverage"], seen["right count, a field missing"]["verification.actual_row_count"]), ({"title": 1}, 2))


@test("#25 a drained queue does not hide a failed target")
def _(tmp):
    with Sites(shop=lambda n, p: Reply(body=detail(None if p == "/1" else p))) as s:
        b = Bench(tmp)
        r = b.run(web_job(pages(s, "shop", 3)))
        f = b.records("footer")[0]
        equal("footer", (f["stop"], f["outcomes"], f["pending"]), ("drained", {"ok": 2, "not_verifiable": 1}, 0))
        equal("nothing was filled in for the missing title", b.titles(), ["/0", "/2"])


@test("#19 a plain import loads no connector and no third-party package")
def _(tmp):
    code = ("import sys; before=set(sys.modules); import gunsmith_core, gunsmith_core.runner, gunsmith_core.deletion, gunsmith_core.__main__; "
            "new=set(sys.modules)-before; import json; top={m.split('.')[0] for m in new}; "
            "print(json.dumps([sorted(t for t in top if t not in sys.stdlib_module_names and t!='gunsmith_core'), sorted(m for m in new if 'connectors' in m)]))")
    done = subprocess.run(command("probe", code), capture_output=True, text=True)
    equal("third-party packages, connectors", json.loads(done.stdout or "null"), [[], []])
    def foreign(paths):
        imports = {line.split()[1].split(".")[0] for path in paths for line in path.read_text().splitlines() if re.match(r"(import|from) \w", line)}
        return sorted(i for i in imports if i not in sys.stdlib_module_names)
    web = ROOT / "gunsmith_core/connectors/web_scrapling.py"
    equal("imports in the source that are not in the standard library", foreign(p for p in (ROOT / "gunsmith_core").rglob("*.py") if p != web), [])
    equal("except in the web connector", foreign([web]), ["anyio", "curl_cffi", "protego", "scrapling"])


main()
