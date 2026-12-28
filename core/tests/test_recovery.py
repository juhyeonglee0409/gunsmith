"""C3 and C8: what survives a kill, what a second run adds, and what a change of engine keeps."""

import json
import os
import signal
import sqlite3
import time
from collections import Counter

from harness import check, equal, main, test
from bench import Bench, FakeClock, child, finished, killed, last_run, web_job
from fake_sites import Reply, Sites, detail, listing
from fixture_connectors import FixtureSearch, FixtureWeb, OtherEngine
from gunsmith_core.job import Grant

ok = lambda n, path: Reply(body=detail("T " + path))
pages = lambda sites, name, n, start=0: [f"{sites.url[name]}/{i}" for i in range(start, start + n)]


def once(bench, expected: int) -> None:
    keys = [r["key"] for r in bench.everything("item")]
    equal("items, and distinct items", (len(keys), len(set(keys))), (expected, expected))
    equal("items in the ledger", bench.storage.ledger._one("SELECT COUNT(*) FROM items")[0], expected)


@test("#7 kill -9 after 100 of 400 items, then resume")
def _(tmp):
    with Sites(shop=lambda n, p: Reply(body=detail("T " + p), delay=0.002)) as s:
        job = web_job(pages(s, "shop", 400))
        process = child(tmp, job)
        items = lambda: sum(b'"type":"item"' in line for p in (tmp / "p" / "output").glob("*/*.jsonl") for line in open(p, "rb"))
        while items() < 100:
            time.sleep(0.01)
        os.kill(process.pid, signal.SIGKILL)
        check("killed", killed(process))
        run, before, arrived = last_run(tmp), items(), s.count("shop")
        check(f"{before} items were on the disk", 100 <= before < 400)
        b = Bench(tmp)
        check("no footer: the run's completion is unverified", not [r for r in b.everything("footer")])
        r = b.run(job, resume=run)
        equal("the same run", (r.run, r.outcomes, r.pending, r.stop), (run, {"ok": 400}, 0, "drained"))
        once(b, 400)
        twice = sum(n - 1 for n in Counter(s.paths("shop")).values())
        check(f"arrivals {s.count('shop')} for 400 pages: only pages in flight were fetched again", twice <= 4)
        unsent = r.requests - s.count("shop")
        check(f"the budget kept what was spent before the kill; {unsent} were reserved and never sent", 0 <= unsent <= 2)
        equal("two headers, the second says resumed", [h["resumed"] for h in b.records("header")], [False, True])


@test("#7 kill between the item write and the ledger commit")
def _(tmp):
    with Sites(shop=ok) as s:
        job = web_job(pages(s, "shop", 30))
        check("killed", killed(child(tmp, job, kill="settle:10")))
        b = Bench(tmp)
        equal("written, but unknown to the ledger", (len(b.everything("item")), b.storage.ledger._one("SELECT COUNT(*) FROM items")[0]), (10, 9))
        r = b.run(job, resume=last_run(tmp))
        equal("outcomes", (r.outcomes, r.pending), ({"ok": 30}, 0))
        once(b, 30)
        arrived, durable = Counter(s.paths("shop")), list(dict.fromkeys(i["source_url"].rsplit("/", 1)[1] for i in b.everything("item")))[:10]
        equal("arrivals of the ten pages whose records were durable", [arrived["/" + p] for p in durable], [1] * 10)
        twice = {p: n for p, n in arrived.items() if n > 1}
        check(f"arrivals {s.count('shop')} for 30 pages, fetched twice: {twice}", len(twice) <= 2)


@test("#8 a list that grows: the second run fetches the list and the new pages")
def _(tmp):
    size = {"n": 7}
    with Sites(shop=lambda n, p: Reply(body=listing([f"/list/{i}" for i in range(size["n"])])) if p == "/list" else ok(n, p)) as s:
        b, url = Bench(tmp), s.url["shop"] + "/list"
        job = web_job(url, [url], revisit="every_run", detail_links="article a[href]")
        equal("first run", (b.run(job).outcomes, s.count("shop")), ({"ok": 8}, 8))
        s.clear()
        size["n"] = 10
        r = b.run(job)
        equal("second run", (sorted(s.paths("shop")), r.outcomes), (["/list", "/list/7", "/list/8", "/list/9"], {"ok": 4}))
        once(b, 10)
        s.clear()
        equal("a third run with nothing new", (b.run(job).outcomes, s.paths("shop")), ({"ok": 1}, ["/list"]))


@test("#8 pages that an earlier run found and could not reach are not lost when the list drops them")
def _(tmp):
    size = {"n": 7}
    with Sites(shop=lambda n, p: Reply(body=listing([f"/list/{i}" for i in range(size["n"])])) if p == "/list" else ok(n, p)) as s:
        b, url = Bench(tmp, per_group=1), s.url["shop"] + "/list"
        r = b.run(web_job(url, [url], revisit="every_run", detail_links="article a[href]", limits={"requests": 4}))
        equal("first run", (s.paths("shop"), r.pending), (["/list", "/list/0", "/list/1", "/list/2"], 4))
        s.clear()
        size["n"] = 1
        r = b.run(web_job(url, [url], revisit="every_run", detail_links="article a[href]"))
        equal("second run", (sorted(s.paths("shop")), r.outcomes), (["/list", "/list/3", "/list/4", "/list/5", "/list/6"], {"ok": 5}))
        once(b, 7)


@test("A fresh run tries again what was refused or failed, and skips what was settled")
def _(tmp):
    well = {"on": False}
    with Sites(shop=lambda n, p: Reply({"/a": 200, "/b": 404, "/c": 403, "/d": 400}[p] if not well["on"] else 200, detail(p))) as s:
        b = Bench(tmp)
        job = web_job([s.url["shop"] + x for x in ("/a", "/b", "/c", "/d")])
        equal("first run", b.run(job).outcomes, {"ok": 1, "absent": 1, "blocked": 1, "failed": 1})
        s.clear()
        well["on"] = True
        equal("second run", (b.run(job).outcomes, sorted(s.paths("shop"))), ({"ok": 2}, ["/c", "/d"]))


@test("#21 a change of engine between runs, in both directions (two standard-library engines)")
def _(tmp):
    for number, (one, two) in enumerate(((FixtureWeb, OtherEngine), (OtherEngine, FixtureWeb))):
        with Sites(shop=ok, busy=lambda n, p: Reply(429, headers={"Retry-After": "3000"}), flaky=lambda n, p: Reply(500) if n in (1, 2) else ok(n, p)) as s:
            print(f"  {one.name} then {two.name}")
            clock = FakeClock()
            b = Bench(tmp, f"p{number}", f"s{number}", clock=clock)
            seeds = pages(s, "shop", 60)
            r = b.run(web_job(seeds, limits={"requests": 25}), one())
            equal("first engine", (s.count("shop"), r.outcomes, r.pending), (25, {"ok": 25}, 35))
            r = b.run(web_job(seeds, limits={"requests": 99}), two())
            equal("second engine", (s.count("shop"), r.outcomes, r.pending), (60, {"ok": 35}, 0))
            once(b, 60)
            equal("no page twice", max(Counter(s.paths("shop")).values()), 1)
            equal("engines in the headers", [h["engine"]["name"] for p in b.storage.outputs() for h in [json.loads(open(p).readline())]].count(two.name), 1)
            b.run(web_job(pages(s, "busy", 4), job="busy"), one())
            n = s.count("busy")
            r = b.run(web_job(pages(s, "busy", 4), job="busy"), two())
            equal("a swap during a rest sends nothing", (s.count("busy") - n, r.stop), (0, "resting"))
            r = b.run(web_job(pages(s, "flaky", 9), job="flaky", limits={"pages": 3, "requests": 50}), one(), tuning=type(b.tuning)(delay=0.0, per_group=1))
            equal("pages and requests with retries", (r.pages, r.requests, r.pending), (3, 5, 6))
            r = b.run(web_job(pages(s, "flaky", 9), job="flaky", limits={"pages": 4, "requests": 50}), two())
            equal("the other engine goes on", (r.pages, r.outcomes, r.pending), (4, {"ok": 4}, 2))


@test("#21 a resumed run keeps its spent budget and its engine-free identities")
def _(tmp):
    with Sites(shop=ok) as s:
        job = web_job(pages(s, "shop", 40), limits={"requests": 30})
        check("killed", killed(child(tmp, job, kill="settle:12")))
        spent = s.count("shop")
        b = Bench(tmp)
        r = b.run(job, OtherEngine(), resume=last_run(tmp))
        unsent = 30 - s.count("shop")
        equal("requests of both parts together", (r.requests, r.stop), (30, "request_limit"))
        check(f"the server heard at most that many; {unsent} were reserved and never sent", 0 <= unsent <= 2)
        check(f"{spent} of them before the kill", 12 <= spent < 30)
        changed = b.run(web_job(pages(s, "shop", 40), limits={"requests": 99}), resume=r.run)
        equal("a run cannot be resumed with another job", (changed.stop, s.count("shop")), ("job_changed", 30 - unsent))
        equal("nor an unknown run", b.run(job, resume="nothing").stop, "unknown_run")


@test("#22 a page of 100 items and a next page, interrupted at three points")
def _(tmp):
    rows = lambda start: "".join(f'<li data-id="{i}" data-title="t{i}"></li>' for i in range(start, start + 100))

    def shop(n, path):
        first = path == "/list"
        return Reply(body=listing([], rows(0 if first else 100) + ('<a rel="next" href="/list?p=2">n</a>' if first else "")))
    for point in ("item:37", "partial:37", "children", "settle:1"):
        with Sites(shop=shop) as s:
            print(f"  killed at {point}")
            url, name = s.url["shop"] + "/list", point.replace(":", "")
            job = web_job(url, [url], revisit="every_run", rows=True) | {"options": {"rows": True, "pagination": "next_link"}}
            check("killed", killed(child(tmp, job, name, name + "s", kill=point)))
            before = (tmp / name / "output" / "job" / f"{last_run(tmp, name)}.jsonl").read_bytes()
            if point == "partial:37":
                check("the last line is half a line", not before.endswith(b"\n"))
            b = Bench(tmp, name, name + "s")
            r = b.run(job, resume=last_run(tmp, name))
            equal("both pages", (sorted(s.paths("shop"))[-1], r.outcomes, r.pending), ("/list?p=2", {"ok": 2}, 0))
            once(b, 200)
            first = Counter(i["data"]["title"] for i in b.everything("item"))
            equal("each of the first 100 once", {first[f"t{i}"] for i in range(100)}, {1})
            arrived = Counter(s.paths("shop"))
            equal("arrivals of the first and the second page", (arrived["/list"], arrived["/list?p=2"]), (1 if point == "settle:1" else 2, 1))
            b.close()


@test("#22 queries to one address stay apart, and one item found twice keeps both sources")
def _(tmp):
    def provider(n, path):
        return Reply(body=json.dumps({"organic": [{"link": "https://museum.example/a?utm_source=x", "title": "A"}, {"link": f"https://museum.example/{n}", "title": str(n)}]}),
                     headers={"Content-Type": "application/json"})
    with Sites(api=provider) as s:
        b, url = Bench(tmp), s.url["api"] + "/search"

        def search(query, page=1):
            return {"version": 1, "project": "demo", "job": "search", "capability": "web_search", "seeds": [url], "scope": [url], "revisit": "once",
                    "limits": {"requests": 1, "pages": 1, "seconds": 30, "spend": 1}, "expected": {"fields": ["link", "title", "position"], "count": 2, "empty_ok": False},
                    "options": {"query": query, "country": "gb", "language": "en", "page": page, "pagination": "none"}}
        grant = Grant((url,), spend=5, cost_per_request=1)
        for job in (search("museum"), search("gallery"), search("museum", 2)):
            equal("one paid request", (b.run(job, FixtureSearch(), grant).outcomes, b.last.spent), ({"ok": 1}, 1.0))
        equal("three requests, one address", s.count("api"), 3)
        equal("the same query again is already done", (b.run(search("museum"), FixtureSearch(), grant).requests, s.count("api")), (0, 3))
        items = b.everything("item")
        equal("the shared link is one item", (len(items), len({i["key"] for i in items})), (4, 4))
        shared = next(i["key"] for i in items if i["data"]["title"] == "A")
        sources = {i["source"] for i in items if i["key"] == shared} | {r["source"] for r in b.everything("source") if r["key"] == shared}
        equal("with three sources in the output", len(sources), 3)
        equal("and in the ledger", b.storage.ledger._one("SELECT COUNT(*) FROM sources WHERE item=?", (shared,))[0], 3)


@test("The ledger can be rebuilt for finished pages when only the output is left of a crashed run")
def _(tmp):
    with Sites(shop=ok) as s:
        job = web_job(pages(s, "shop", 10))
        check("killed", killed(child(tmp, job, kill="settle:6")))
        b = Bench(tmp)
        n = s.count("shop")
        r = b.run(job)                                              # a fresh run, not a resume
        equal("it starts from what the crashed run left", (r.outcomes, r.pending), ({"ok": 4}, 0))
        once(b, 10)
        db = sqlite3.connect(tmp / "p" / "ledger.sqlite")
        equal("the crashed run is marked", db.execute("SELECT COUNT(*) FROM runs WHERE stop='interrupted'").fetchone()[0], 1)


main()
