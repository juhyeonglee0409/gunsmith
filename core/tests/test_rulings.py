"""Accounting, rechecks, policy requests and repeated barriers."""

import json
import sqlite3
import threading
import time

from harness import raises, check, equal, main, test
from bench import snapshot, Bench, FakeClock, child, cli, finished, killed, on_disk, star, web_job
from fake_sites import Reply, Sites, detail
from fixture_connectors import FixtureSearch, FixtureWeb, OtherEngine
from gunsmith_core.connector import Item
from gunsmith_core.deletion import forget
from gunsmith_core.job import Grant
from gunsmith_core.keys import LimitGroup, site_group
from gunsmith_core.optout import OptOut

ok = lambda n, path: Reply(body=detail("T " + path))
JSON = {"Content-Type": "application/json"}
FOUND = json.dumps({"organic": [{"link": "https://m.example/a", "title": "a"}, {"link": "https://m.example/b", "title": "b"}]})
paid = lambda n, p: Reply(body=FOUND, headers=JSON)


# ---------------------------------------------------------------- 4.4: money

def search_job(sites, pages, spend=5, name="api", job="search") -> dict:
    urls = [f"{sites.url[name]}/search/{p}" for p in pages]
    return {"version": 1, "project": "demo", "job": job, "capability": "web_search", "seeds": urls, "scope": urls, "revisit": "every_run",
            "limits": {} if spend is None else {"spend": spend}, "expected": {"fields": ["link", "title"], "count": 2, "empty_ok": False},
            "options": {"query": "q", "country": "gb", "language": "en", "page": 1, "pagination": "none"}}


def confirm(tmp, ceiling, hours="1", job="search"):
    return cli(tmp, "confirm", "cost", "--project", "demo", "--job", job, "--credential", "fixture-search", "main", "--ceiling", str(ceiling), "--hours", hours, typed="yes\n")[0]


def grant(job, **more):
    return Grant(tuple(job["scope"]), cost_per_request=1, **more)


def money(report) -> tuple:
    """(ceiling, settled, reserved, uncertain, remaining) of the confirmation, as the run reports it."""
    c = report.costs["confirmations"][0]
    return tuple(c[k] for k in ("ceiling", "settled", "reserved", "uncertain", "remaining"))


@test("4.4 #14 one confirmation of 2 units, three runs of 2 units: 2, 0, 0")
def _(tmp):
    with Sites(api=paid) as s:
        job = search_job(s, (1, 2))
        confirm(tmp, 2)
        seen = []
        for name, engine in (("a", FixtureSearch), ("a", FixtureSearch), ("b", FixtureSearch)):
            before = s.count("api")
            r = Bench(tmp, name).run(job, engine(), grant(job))
            seen.append((s.count("api") - before, r.stop, r.spent, money(r)))
        equal("arrivals and stop of each run", [x[:3] for x in seen], [(2, "drained", 2.0), (0, "spend_limit", 0.0), (0, "spend_limit", 0.0)])
        equal("what each run reports", [x[3] for x in seen], [(2, 2, 0, 0, 0)] * 3)
        b = Bench(tmp, "b")
        r = b.run(job, FixtureSearch(), grant(job, spend=1))
        equal("the caller's own money is another matter", (s.count("api"), r.spent, r.stop, money(r)), (3, 1.0, "spend_limit", (2, 2, 0, 0, 0)))
        equal("an explicit zero still allows nothing", (b.run(job, FixtureSearch(), grant(job, spend=0)).stop, s.count("api")), ("spend_limit", 3))
        code, text = cli(tmp, "cost", "list")
        check("the operator can see it", code == 0 and all(x in text for x in ("ceiling 2", "settled 2", "reserved 0", "uncertain 0", "remaining 0")), text)
        confirm(tmp, 2)
        r = b.run(job, FixtureSearch(), grant(job))
        equal("a new confirmation is a new sum", (s.count("api"), r.outcomes, money(r)), (5, {"ok": 2}, (2, 2, 0, 0, 0)))


@test("4.4 #14 1 + 1 over two runs, a resumed run, and the job's own ceiling beside it")
def _(tmp):
    with Sites(api=paid) as s:
        one, two = search_job(s, (1,)), search_job(s, (1, 2, 3))
        confirm(tmp, 2)
        b = Bench(tmp, per_group=1)
        equal("first unit", (b.run(one, FixtureSearch(), grant(one)).spent, money(b.last)), (1.0, (2, 1, 0, 0, 1)))
        r = b.run(two, FixtureSearch(), grant(two))
        equal("second unit, and no third", (r.spent, r.stop, r.pending, s.count("api"), money(r)), (1.0, "spend_limit", 2, 2, (2, 2, 0, 0, 0)))
        confirm(tmp, 5)
        r = b.run(two, FixtureSearch(), grant(two), resume=r.run)
        equal("resumed with new money: only what is left, counted once", (r.spent, r.outcomes, s.count("api"), money(r)), (3.0, {"ok": 3}, 4, (5, 2, 0, 0, 3)))
        low = search_job(s, (1, 2, 3), spend=1)
        r = b.run(low, FixtureSearch(), grant(low))
        equal("the job's ceiling holds as well", (r.spent, r.stop, money(r)), (1.0, "spend_limit", (5, 3, 0, 0, 2)))
        free = search_job(s, (1, 2, 3), spend=None)
        r = b.run(free, FixtureSearch(), grant(free))
        equal("without a ceiling of its own the confirmation is the limit", (r.spent, r.stop, money(r)), (2.0, "spend_limit", (5, 5, 0, 0, 0)))


@test("4.4 #14 #21 another transport and another folder draw on the same sum")
def _(tmp):
    class Second(FixtureSearch):
        name = "fixture_search_two"

        def fetch(self, target, url, timeout):
            return FixtureWeb.fetch(self, target, url, timeout)
    with Sites(api=paid) as s:
        confirm(tmp, 2)
        seen = []
        for name, engine, page_ in (("a", FixtureSearch, 1), ("b", Second, 2), ("a", Second, 3), ("c", FixtureSearch, 4)):
            job = search_job(s, (page_,))
            r = Bench(tmp, name).run(job, engine(), grant(job))
            seen.append((s.count("api"), r.stop, money(r)))
        equal("arrivals so far, stop, the books", seen, [(1, "drained", (2, 1, 0, 0, 1)), (2, "drained", (2, 2, 0, 0, 0)), (2, "spend_limit", (2, 2, 0, 0, 0)), (2, "spend_limit", (2, 2, 0, 0, 0))])


@test("4.4 #14 the latest confirmation counts: no return to an older one, no adding up")
def _(tmp):
    with Sites(api=paid) as s:
        job = search_job(s, (1, 2, 3))
        confirm(tmp, 9, hours="5")
        confirm(tmp, 1, hours="1")
        clock = FakeClock(time.time() + 1)
        b = Bench(tmp, clock=clock, per_group=1)
        r = b.run(job, FixtureSearch(), grant(job))
        equal("1 unit, not 10", (s.count("api"), r.stop), (1, "spend_limit"))
        clock.now += 3700
        r = b.run(job, FixtureSearch(), grant(job))
        equal("when it has ended the older one does not come back", (s.count("api"), r.stop), (1, "needs_confirmation"))


@test("4.4 #11 #14 #23 a race for the last unit")
def _(tmp):
    slow = lambda n, p: Reply(body=FOUND, headers=JSON, delay=0.1)
    with Sites(api=slow) as s:
        job = search_job(s, (1,))
        confirm(tmp, 1)
        runs = [child(tmp, job, f"r{i}", connector="FixtureSearch", grant={"cost_per_request": 1}) for i in range(4)]
        stops = sorted(finished(r)["stop"] for r in runs)
        equal("four processes with four folders: arrivals", s.count("api"), 1)
        check("the others say why not", stops.count("drained") == 1 and set(stops) <= {"drained", "spend_limit", "billing_uncertain", "groups_unavailable"}, stops)
    b = Bench(tmp, "z", "zs")
    authority = type("A", (), {"id": 7, "ceiling": 3})()
    got, barrier = [], threading.Barrier(8)

    def take(i):
        barrier.wait()
        got.append(b.state.charge("j", "g", f"r{i}", 1, 0.0, authority))
    threads = [threading.Thread(target=take, args=(i,)) for i in range(8)]
    [t.start() for t in threads], [t.join() for t in threads]
    equal("eight threads for three units", sum(g is not None for g in got), 3)


@test("4.4 #14 #23 an uncertain unit beside a settled one, and what clears it")
def _(tmp):
    lost = {"at": 2}
    with Sites(api=lambda n, p: Reply(drop=True) if n == lost["at"] else paid(n, p)) as s:
        job = search_job(s, (1, 2, 3))
        confirm(tmp, 4)
        b = Bench(tmp, per_group=1)
        r = b.run(job, FixtureSearch(), grant(job))
        equal("one settled, one uncertain, two left", (s.count("api"), r.stop, r.pending, money(r)), (2, "billing_uncertain", 1, (4, 1, 0, 1, 2)))
        equal("the run's own amounts", {k: r.costs["run"][k] for k in ("settled", "reserved", "uncertain")}, {"settled": 1, "reserved": 0, "uncertain": 1})
        footer = b.records("footer")[0]
        equal("the same in the output", footer["costs"], r.costs)
        equal("two units are left, and nothing is sent again", (b.run(job, FixtureSearch(), grant(job)).stop, Bench(tmp, "q").run(job, FixtureSearch(), grant(job)).stop, s.count("api")), ("billing_uncertain", "billing_uncertain", 2))
        equal("nor with the caller's own money", (b.run(job, FixtureSearch(), grant(job, spend=9)).stop, s.count("api")), ("billing_uncertain", 2))
        number = b.state._db.execute("SELECT id FROM charges WHERE state='uncertain'").fetchone()[0]
        check("listed as a charge that waits", f"charge {number}\t" in cli(tmp, "cost", "list")[1], cli(tmp, "cost", "list")[1])
        before = [tuple(x) for x in b.state._db.execute("SELECT * FROM charges")]
        told = "the bill of the provider shows no such request\nbilling page, 23 December\nyes\n"
        refused = {"a pipe": (None, "0"), "silence": ("\n", "0"), "no evidence": ("not charged\n\nyes\n", "0"), "a typed no": ("not charged\nseen\nno\n", "0"), "more than was reserved": (told, "2"), "less than nothing": (told, "-1"), "no number": (told, "x")}
        for name, (typed, amount) in refused.items():
            code, _ = cli(tmp, "cost", "settle", str(number), f"--amount={amount}", typed=typed)
            equal(name, (code != 0, [tuple(x) for x in b.state._db.execute("SELECT * FROM charges")] == before), (True, True))
        equal("a charge that is settled", cli(tmp, "cost", "settle", str(number - 1), "--amount", "0", typed=told)[0], 1)
        equal("proven not charged", (cli(tmp, "cost", "settle", str(number), "--amount", "0", typed=told)[0], s.count("api")), (0, 2))
        kept = b.state._db.execute("SELECT reserved, settled, reason, reference FROM settlements").fetchone()
        equal("kept with its reason", tuple(kept), (1000000, 0, "the bill of the provider shows no such request", "billing page, 23 December"))
        r = b.run(job, FixtureSearch(), grant(job))
        equal("the unit is free again, on the same confirmation", (s.count("api"), r.outcomes, money(r)), (5, {"ok": 3}, (4, 4, 0, 0, 0)))


@test("4.4 #23 a smaller bill, and a confirmation given while the answer was still out")
def _(tmp):
    with Sites(api=lambda n, p: Reply(500) if n == 1 else paid(n, p)) as s:
        job = search_job(s, (1,))
        confirm(tmp, 2)
        b = Bench(tmp, per_group=1)
        b.run(job, FixtureSearch(), grant(job))
        number = b.state._db.execute("SELECT id FROM charges").fetchone()[0]
        cli(tmp, "cost", "settle", str(number), "--amount", "0.25", typed="partly charged\nbill\nyes\n")
        r = b.run(job, FixtureSearch(), grant(job))
        equal("0.25 of 1 was charged", (s.count("api"), money(r)), (2, (2, 1.25, 0, 0, 0.75)))
    with Sites(api=lambda n, p: Reply(drop=True)) as s:
        job = search_job(s, (1,), job="other")
        confirm(tmp, 1, job="other")
        b = Bench(tmp, "w", per_group=1)

        class Meanwhile(FixtureSearch):
            def fetch(self, *args):
                confirm(tmp, 5, job="other")            # the operator does not know yet that this answer gets lost
                return super().fetch(*args)
        b.run(job, Meanwhile(), grant(job))
        equal("it is no permission to pay again", (b.run(job, FixtureSearch(), grant(job)).stop, s.count("api")), ("billing_uncertain", 1))


@test("4.4 #7 #23 a crash before the answer, and a deletion, keep the books")
def _(tmp):
    with Sites(api=paid) as s:
        job = search_job(s, (1, 2))
        confirm(tmp, 3)
        check("killed", killed(child(tmp, job, "a", connector="FixtureSearch", grant={"cost_per_request": 1}, kill="sent:1", tuning={"per_group": 1})))
        a = Bench(tmp, "a", per_group=1)
        first = next(p.stem for p in a.storage.outputs())
        code, text = cli(tmp, "cost", "list")
        check("one unit is reserved", "reserved 1" in text and "remaining 2" in text, text)
        r = a.run(job, FixtureSearch(), grant(job), resume=first)
        equal("resumed: uncertain, counted once", (r.stop, s.count("api"), money(r)), ("billing_uncertain", 1, (3, 0, 0, 1, 2)))
        forget(job["seeds"][0], a.storage, a.state)
        r = Bench(tmp, "b").run(job, FixtureSearch(), grant(job))
        equal("after a deletion, and from another folder", (r.stop, s.count("api"), money(r)), ("billing_uncertain", 1, (3, 0, 0, 1, 2)))
        confirm(tmp, 2)
        r = a.run(job, FixtureSearch(), grant(job))
        equal("new authority has its own sum", (r.outcomes, s.count("api"), money(r)), ({"ok": 2}, 3, (2, 2, 0, 0, 0)))
        old = [tuple(x) for x in a.state._db.execute("SELECT state, SUM(amount) FROM charges GROUP BY confirmation, state ORDER BY confirmation")]
        equal("and the old liability stays", old, [("uncertain", 1000000), ("settled", 2000000)])


@test("4.4 the limits that stop a paid send first leave no money reserved")
def _(tmp):
    with Sites(api=paid) as s:
        job = search_job(s, (1, 2, 3)) | {"limits": {"requests": 1, "spend": 5}}
        confirm(tmp, 5)
        b = Bench(tmp, per_group=1)
        r = b.run(job, FixtureSearch(), grant(job))
        equal("request limit", (r.stop, s.count("api"), money(r)), ("request_limit", 1, (5, 1, 0, 0, 4)))


@test("4.4 #13 #14 a paid job that also looks at robots.txt")
def _(tmp):
    class Both(FixtureSearch):
        def fetch(self, target, url, timeout):
            return (FixtureWeb if target.role == "robots" else FixtureSearch).fetch(self, target, url, timeout)
    answers = {"it answers": (Reply(404), ("drained", 2, (5, 2, 0, 0, 3))), "it is lost": (Reply(drop=True), ("billing_uncertain", 1, (5, 0, 0, 1, 4)))}
    for number, (name, (robots, expected)) in enumerate(answers.items()):
        with Sites(api=lambda n, p: robots if p == "/robots.txt" else paid(n, p)) as s:
            home = tmp / str(number)
            job = search_job(s, (1,))
            confirm(home, 5)
            b = Bench(home)
            r = b.run(job, Both(), grant(job), **ROBOTS)
            equal(name, (r.stop, s.count("api"), money(r)), expected)


@test("4.4 what older versions left behind")
def _(tmp):
    with Sites(api=paid) as s:
        job = search_job(s, (1,))
        confirm(tmp, 5)
        b = Bench(tmp, "a")
        b.run(job, FixtureSearch(), grant(job))
        s.clear()
        b.state._db.execute("DELETE FROM charges")      # 0.1.1 knew this only in the ledger of the folder
        b.storage.ledger._db.execute("UPDATE reservations SET state='uncertain', charge=NULL")
        equal("an uncertain charge of the folder", (b.run(job, FixtureSearch(), grant(job)).stop, s.count("api")), ("billing_uncertain", 0))
        equal("is then known to every folder", (Bench(tmp, "b").run(job, FixtureSearch(), grant(job)).stop, s.count("api")), ("billing_uncertain", 0))
        b.run(job, FixtureSearch(), grant(job))
        equal("and is taken over once", b.state._db.execute("SELECT COUNT(*) FROM charges").fetchone()[0], 1)
        b.state._db.execute("DELETE FROM charges")
        b.state._db.execute("UPDATE confirmations SET version=NULL")
        equal("a confirmation from before the sums were kept has to be given again", (Bench(tmp, "c").run(job, FixtureSearch(), grant(job)).stop, s.count("api")), ("needs_confirmation", 0))


# ---------------------------------------------------------------- 4.1: a new review

ASKS = '<html><head><title>Verify</title></head><body><p>Please verify you are human</p><div class="g-recaptcha"></div></body></html>'


class Gate:
    def __init__(self, then=ok, robots=None):
        self.up, self.then, self.robots = True, then, robots

    def __call__(self, n, path):
        if path == "/robots.txt" and self.robots is not None:
            return self.robots(n)
        return Reply(200, ASKS) if self.up else self.then(n, path)


def held(tmp, s, name="p", n=3, **more):
    b = Bench(tmp, name, name + "s", per_group=1, **{k: v for k, v in more.items() if k == "clock"})
    job = web_job([f"{s.url['gate']}/{i}" for i in range(n)])
    b.run(job, **{k: v for k, v in more.items() if k != "clock"})
    s.clear()
    return b, job, s.url["gate"][7:], b.state.checks()[0]


def correct(tmp, label, number, evidence="own browser", name="p", *more, reason="it is the shop"):
    return cli(tmp, "bot-check", "correct", label, str(number), *more, typed=f"{reason}\n{evidence}\nyes\n", state=name + "s")


@test("4.1 #18 after a look that settled nothing, new evidence allows one more")
def _(tmp):
    looks = {"no answer": Reply(drop=True), "an error": Reply(500), "a missing field": Reply(body=detail(None)), "a refusal": Reply(403, detail("no")), "a rate limit": Reply(429, headers={"Retry-After": "60"})}
    for number, (name, first) in enumerate(looks.items()):
        answer = [first]
        gate = Gate(lambda n, p: answer[0] or ok(n, p))
        with Sites(gate=gate) as s:
            clock, p = FakeClock(time.time()), f"p{number}"
            b, job, label, c = held(tmp, s, p, clock=clock)
            gate.up = False
            correct(tmp, label, c.id, name=p)
            r = b.run(job)
            clock.now += 86400
            equal(f"{name}: nothing by itself, a day later", (b.run(job).requests, s.count("gate")), (0, 1))
            equal("  the same evidence is not new", (correct(tmp, label, c.id, " Own  browser", p)[0], len(b.state.corrections())), (1, 1))
            code, text = correct(tmp, label, c.id, "seen again on the 24th", p)
            equal("  new evidence is", (code, len(b.state.corrections()), s.count("gate")), (0, 2, 1))
            check("  the earlier look is shown", b.state.corrections()[0].result in text, text)
            a, z = b.state.corrections()
            equal("  linked, and about the same thing", (z.previous, z.check, z.job, z.target, a.state, z.state), (a.id, a.check, a.job, a.target, "finished", "recorded"))
            answer[0] = None
            r = b.run(job)
            equal("  one look, then the others", (r.outcomes, s.count("gate"), b.state.corrections()[1].result, b.state.checks()), ({"ok": 3}, 4, "ok/content", []))
            equal("  the earlier result stays", b.state.corrections()[0].result, a.result)


@test("4.1 #7 #18 also after a crash, but not while somebody is looking")
def _(tmp):
    gate = Gate()
    with Sites(gate=gate) as s:
        b, job, label, c = held(tmp, s)
        gate.up = False
        correct(tmp, label, c.id)
        equal("a correction that waits is not doubled", (correct(tmp, label, c.id, "other evidence")[0], len(b.state.corrections())), (1, 1))
        check("killed", killed(child(tmp, job, "p", "ps", kill="sent", tuning={"per_group": 1})))
        lock = b.state.lock_for(LimitGroup(c.group, label))
        lock.acquire()
        equal("while the site is in use", (correct(tmp, label, c.id, "other evidence")[0], len(b.state.corrections())), (1, 1))
        lock.release()
        equal("afterwards", (correct(tmp, label, c.id, "other evidence")[0], len(b.state.corrections())), (0, 2))
        runs = []

        def then(n, path):                              # whoever has the site stays at work until the others are done
            until = time.monotonic() + 30
            while path != "/0" and sum(x.poll() is not None for x in runs) < 2 and time.monotonic() < until:
                time.sleep(0.01)
            return ok(n, path)
        gate.then = then
        runs += [child(tmp, job, "p", "ps", tuning={"per_group": 1}) for _ in range(3)]
        [finished(x) for x in runs]
        equal("three processes: one look, then each page once", (sorted(s.paths("gate")), b.state.corrections()[1].result), (["/0", "/0", "/1", "/2"], "ok/content"))


@test("4.1 #18 a page that is gone clears nothing; another page of the job may")
def _(tmp):
    gate = Gate(lambda n, p: Reply(404) if p == "/0" else ok(n, p))
    with Sites(gate=gate, other=lambda n, p: Reply(500)) as s:
        b, job, label, c = held(tmp, s)
        b.run(web_job(s.url["other"] + "/1"))           # the same job waits for this one too, on another site
        gate.up = False
        correct(tmp, label, c.id)
        r = b.run(job)
        equal("absent, and still held", (r.outcomes.get("absent"), s.count("gate"), b.state.checks()[0].id), (1, 1, c.id))
        project = ("--project", str(tmp / "p"))
        equal("the same page again", (correct(tmp, label, c.id, "new")[0], correct(tmp, label, c.id, "new", "p", *project, "--page", s.url["gate"] + "/0")[0]), (1, 1))
        equal("a page nobody waits for, and one of another site", (correct(tmp, label, c.id, "new", "p", *project, "--page", s.url["gate"] + "/9")[0], correct(tmp, label, c.id, "new", "p", *project, "--page", s.url["other"] + "/1")[0]), (1, 1))
        equal("a page that waits", correct(tmp, label, c.id, "new", "p", *project, "--page", s.url["gate"] + "/2")[0], 0)
        b.run(job)
        equal("that one first, then the rest", (s.paths("gate"), b.titles(), b.state.checks()), (["/0", "/2", "/1"], ["T /1", "T /2"], []))


@test("4.1 #18 a resumed run takes the new review up as well")
def _(tmp):
    answer = [Reply(500)]
    gate = Gate(lambda n, p: answer[0] or ok(n, p))
    with Sites(gate=gate) as s:
        b, job, label, c = held(tmp, s)
        gate.up = False
        correct(tmp, label, c.id)
        r = b.run(job)
        correct(tmp, label, c.id, "new")
        answer[0] = None
        equal("resumed", (b.run(job, resume=r.run).outcomes, s.count("gate")), ({"ok": 3}, 4))


@test("4.1 #14 #18 a paid look that got lost needs the money cleared as well")
def _(tmp):
    state = {"up": True, "lost": True}
    with Sites(api=lambda n, p: Reply(200, ASKS) if state["up"] else Reply(drop=True) if state["lost"] else paid(n, p)) as s:
        job = search_job(s, (1,))
        b = Bench(tmp, "p", "state", per_group=1)
        b.run(job, FixtureSearch(), grant(job, spend=5))
        c = b.state.checks()[0]
        state["up"] = False
        fix = lambda evidence: cli(tmp, "bot-check", "correct", c.group, str(c.id), typed=f"no check\n{evidence}\nyes\n")[0]
        s.clear()
        fix("one")
        b.run(job, FixtureSearch(), grant(job, spend=5))
        state["lost"] = False
        equal("a new review alone sends nothing", (fix("two"), b.run(job, FixtureSearch(), grant(job, spend=5)).stop, s.count("api"), b.state.corrections()[1].state), (0, "billing_uncertain", 1, "recorded"))
        confirm(tmp, 1)
        equal("with a confirmation it is one paid look", (b.run(job, FixtureSearch(), grant(job)).outcomes, s.count("api"), b.state.checks()), ({"ok": 1}, 2, []))


# ---------------------------------------------------------------- 4.2: robots.txt

ALLOW, DENY, SOME = "User-agent: *\nDisallow:\n", "User-agent: *\nDisallow: /\n", "User-agent: *\nDisallow: /1\n"
ROBOTS = {"robots_txt_obey": True, "robots_parser": star}


def on_robots(tmp, s, gate, name="p", **more):
    """A run whose robots.txt lookup was read as a check."""
    gate.robots, gate.up = (lambda n: Reply(200, ASKS)), False
    return held(tmp, s, name, **ROBOTS, **more)


@test("4.2 #13 #18 a mistake on robots.txt: one lookup, and its answer decides")
def _(tmp):
    cases = {"allows": (lambda n: Reply(body=ALLOW), ["/robots.txt", "/0", "/1", "/2"], {"ok": 3}, "robots/settled", True), "allows some": (lambda n: Reply(body=SOME), ["/robots.txt", "/0", "/2"], {"ok": 2, "not_verifiable": 1}, "robots/settled", True),
             "there is none": (lambda n: Reply(404), ["/robots.txt", "/0", "/1", "/2"], {"ok": 3}, "robots/settled", True), "allows nothing": (lambda n: Reply(body=DENY), ["/robots.txt"], {"not_verifiable": 3}, "robots/disallowed", False),
             "an error": (lambda n: Reply(500), ["/robots.txt"], {"not_verifiable": 3}, "robots/robots_unreachable", False), "no answer": (lambda n: Reply(drop=True), ["/robots.txt"], {"not_verifiable": 3}, "robots/robots_unknown", False),
             "a redirect": (lambda n: Reply(302, headers={"Location": "/r.txt"}), ["/robots.txt"], {"not_verifiable": 3}, "robots/redirect_not_followed", False), "unreadable": (lambda n: Reply(body="Disallow: x\nGARBAGE"), ["/robots.txt"], {"not_verifiable": 3}, "robots/robots_unknown", False),
             "a rate limit": (lambda n: Reply(429, headers={"Retry-After": "9000"}), ["/robots.txt"], {}, "robots/rate_limited", False), "a check again": (lambda n: Reply(200, ASKS), ["/robots.txt"], {}, "robots/bot_check_interactive", False)}
    for number, (name, (then, paths, outcomes, result, opened)) in enumerate(cases.items()):
        gate, p = Gate(), f"p{number}"
        with Sites(gate=gate) as s:
            b, job, label, c = on_robots(tmp, s, gate, p)
            if not number:
                equal("the occurrence says what it was about", (c.about, c.evidence["lookup"], b.records("target")[0]["reason"]), ("lookup", s.url["gate"] + "/robots.txt", "robots_unsettled"))
                equal("untouched, it sends nothing", (b.run(job, **ROBOTS).requests, b.run(job).requests), (0, 0))
                equal("a page cannot be named for it", correct(tmp, label, c.id, "x", p, "--page", s.url["gate"] + "/0")[0], 1)
            code, text = correct(tmp, label, c.id, name=p)
            equal(f"{name}: recorded, nothing sent", (code, s.count("gate"), b.state.corrections()[0].about), (0, 0, "lookup"))
            if not number:
                check("the lookup is shown", s.url["gate"] + "/robots.txt" in text, text)
                equal("a run without the robots check does not use it", (b.run(job).requests, b.state.corrections()[0].state), (0, "recorded"))
            gate.robots = then
            r = b.run(job, **ROBOTS)
            equal("  arrivals and outcomes", (sorted(s.paths("gate")), r.outcomes), (sorted(paths), outcomes))
            equal("  first the lookup; it takes no page", (s.paths("gate")[0], r.pages), ("/robots.txt", len(paths) - 1))
            still = b.state.checks()
            equal("  how it ended, and whether the site is open", (b.state.corrections()[0].result, not still, b.group(s, "gate").dropped), (result, opened, not opened))
            if not opened:
                gate.robots = lambda n: Reply(body=ALLOW)
                before = s.count("gate")
                equal("  no second lookup by itself", (b.run(job, **ROBOTS).requests, s.count("gate") - before), (0, 0))
                equal("  a renewed check is a new question", still[0].id > c.id, "check" in name)


@test("4.2 #18 a page is not cleared by a lookup, and a lookup is not guessed")
def _(tmp):
    gate = Gate()
    with Sites(gate=gate) as s:                         # the page is held; robots.txt answers normally
        gate.robots = lambda n: Reply(body=ALLOW)
        b, job, label, c = held(tmp, s, **ROBOTS)
        equal("about a page", (c.about, c.target is not None), ("page", True))
        gate.up = False
        b.run(job, **ROBOTS)
        equal("held", s.count("gate"), 0)
        forget(s.url["gate"] + "/0", b.storage, b.state)
        code, text = correct(tmp, label, c.id)
        equal("its page was deleted: no lookup is made of it", (b.state.checks()[0].about, code, len(b.state.corrections())), ("deleted", 1, 0))
        b.state._db.execute("UPDATE checks SET about=NULL")
        equal("an old record that does not say which", (correct(tmp, label, c.id)[0], len(b.state.corrections())), (1, 0))

    gate = Gate()
    with Sites(gate=gate) as s:                         # both in the same incident
        b, job, label, c = on_robots(tmp, s, gate, "q")
        page = {"status": 200, "signal": "verification screen"}
        b.state.add_observation(c, "interactive", time.time(), job=c.job, target="0" * 64, evidence=page, about="page")
        correct(tmp, label, c.id, name="q")
        gate.robots = lambda n: Reply(body=ALLOW)
        r = b.run(job, **ROBOTS)
        now = b.state.checks()[0]
        equal("robots.txt is cleared, the page that asked as well is not", (s.paths("gate"), now.id > c.id, now.about, now.target, now.state, b.group(s, "gate").dropped), (["/robots.txt"], True, "page", "0" * 64, "open", True))

    gate = Gate()
    with Sites(gate=gate) as s:                         # a page question, then a lookup question on the way to its correction
        gate.robots = lambda n: Reply(body=ALLOW)
        b, job, label, first = held(tmp, s, "r", **ROBOTS)
        correct(tmp, label, first.id, name="r")
        gate.robots, gate.up = (lambda n: Reply(200, ASKS)), False
        b.run(job, **ROBOTS)
        second = b.state.checks()[0]
        equal("the lookup is a question of its own", (second.id > first.id, second.about, b.state.corrections()[0].state), (True, "lookup", "recorded"))
        correct(tmp, label, second.id, name="r")
        gate.robots = lambda n: Reply(body=ALLOW)
        s.clear()
        r = b.run(job, **ROBOTS)
        equal("then the page that was corrected before, alone, then the rest", (s.paths("gate"), r.outcomes, b.state.checks()), (["/robots.txt", "/0", "/1", "/2"], {"ok": 3}, []))
        equal("each correction was used for its own question", [x.result for x in b.state.corrections()], ["ok/content", "robots/settled"])


@test("4.2 #13 #18 two sites that share one budget")
def _(tmp):
    class Shared(FixtureWeb):
        def limit_group(self, target):
            return LimitGroup("shared:x", "shared")
    for number, (name, rules, paths, outcomes, pending) in enumerate((("allowed", ALLOW, ["/robots.txt", "/0"], {"ok": 2}, 0), ("disallowed", DENY, ["/robots.txt"], {"not_verifiable": 1}, 1))):
        up = [True]
        with Sites(a=lambda n, p: Reply(200, ASKS) if up[0] else Reply(body=rules) if p == "/robots.txt" else ok(n, p),
                   z=lambda n, p: Reply(body=ALLOW) if p == "/robots.txt" else ok(n, p)) as s:
            b, state = Bench(tmp, f"p{number}", f"p{number}s", per_group=1), f"p{number}"
            job = web_job([s.url["a"] + "/0", s.url["z"] + "/0"])
            b.run(job, Shared(), **ROBOTS)
            equal(f"{name}: both wait", (s.paths("a"), s.count("z"), b.last.pending), (["/robots.txt"], 0, 2))
            s.clear()
            up[0] = False
            correct(tmp, "shared", b.state.checks()[0].id, name=state)
            r = b.run(job, Shared(), **ROBOTS)
            equal("  the one that was corrected", (s.paths("a"), r.outcomes, r.pending), (paths, outcomes, pending))
            equal("  the other one", s.count("z"), 0 if pending else 2)
            if pending:
                equal("  each says why", sorted(t["reason"] for t in b.records("target")), ["robots_disallowed", "robots_unsettled"])


@test("4.2 #13 #18 the other rules hold for the lookup too, and it can be reviewed again")
def _(tmp):
    gate = Gate()
    with Sites(gate=gate, free=ok) as s:
        clock = FakeClock(time.time())
        b, job, label, c = on_robots(tmp, s, gate, clock=clock)
        correct(tmp, label, c.id)
        gate.robots = lambda n: Reply(500)
        group = site_group(s.url["gate"])
        g = b.state.group(group.id)
        g.provider_until = clock.now + 5000
        b.state.save(group, g)
        equal("a wait of the site", (b.run(job, **ROBOTS).requests, b.state.corrections()[0].state), (0, "recorded"))
        clock.now += 5001
        one = job | {"seeds": [s.url["free"] + "/x"] + job["seeds"], "scope": job["scope"] + [s.url["free"] + "/"], "limits": {"requests": 1}}
        b.run(one, **ROBOTS)
        equal("no request left", (s.count("gate"), b.state.corrections()[0].state), (0, "recorded"))
        equal("every page opted out", (b.run(job | {"job": "job"}, optout=OptOut([s.url["gate"] + f"/{i}" for i in range(3)]), **ROBOTS).requests, b.state.corrections()[0].state), (0, "recorded"))
    gate = Gate()
    with Sites(gate=gate) as s:
        b, job, label, c = on_robots(tmp, s, gate, "q")
        correct(tmp, label, c.id, name="q")
        gate.robots = lambda n: Reply(500)
        b.run(job, **ROBOTS)
        gate.robots = lambda n: Reply(body=ALLOW)
        equal("after an error: the same evidence, then new evidence", (correct(tmp, label, c.id, name="q")[0], correct(tmp, label, c.id, "new", "q")[0]), (1, 0))
        equal("one more lookup, then the pages", (b.run(job, **ROBOTS).outcomes, s.paths("gate")), ({"ok": 3}, ["/robots.txt", "/robots.txt", "/0", "/1", "/2"]))
    gate = Gate()
    with Sites(gate=gate) as s:
        class Broken(FixtureWeb):
            def fetch(self, *args):
                super().fetch(*args)
                raise RuntimeError("broken")
        b, job, label, c = on_robots(tmp, s, gate, "r")
        correct(tmp, label, c.id, name="r")
        b.run(job, Broken(), **ROBOTS)
        equal("a connector that fails", (s.count("gate"), b.state.corrections()[0].result, b.state.checks()[0].id), (1, "robots/callback_error", c.id))


# ---------------------------------------------------------------- 4.3: screens that look alike

FRENCH = '<html><head><title>Just a moment...</title></head><body><h1>boutique.example</h1><p>Vérifiez que vous êtes un être humain</p><p>Référence 7f{}a9, {}</p></body></html>'


@test("4.3 #17 screens that look alike are grouped, and the run stops repeating them")
def _(tmp):
    up = [True]
    with Sites(gate=lambda n, p: Reply(200, FRENCH.format(n, "10.0.0.%d" % n)) if up[0] else ok(n, p), free=ok) as s:
        b = Bench(tmp, per_group=1)
        gate = [f"{s.url['gate']}/{i}" for i in range(8)]
        job = web_job(gate + [f"{s.url['free']}/{i}" for i in range(3)])
        r = b.run(job)
        equal("two looks, the rest waits, other sites go on", (s.count("gate"), s.count("free"), r.outcomes, r.pending), (2, 3, {"not_verifiable": 2, "ok": 3}, 6))
        t = [x for x in b.records("target") if "/" in x["source"]["url"] and x["source"]["url"].startswith(s.url["gate"])]
        equal("why", ({x["reason"] for x in t}, len({x["evidence"]["screen"] for x in t if x["outcome"]})), ({"possible_bot_check"}, 1))
        equal("one event for all of them", [(e["group"], e["count"]) for e in b.records("event") if e["event"] == "same_screen"], [(s.url["gate"][7:], 2)])
        g = b.group(s, "gate")
        equal("no question, no rest, no drop, no item", (b.state.checks(), g.until, g.dropped, g.block_streak, [i for i in b.everything("item") if s.url["gate"] in i["source_url"]]), ([], 0.0, False, 0, []))
        text = cli(tmp, "bot-check", "list")[1]
        check("the operator sees the group once", text.count(s.url["gate"][7:]) == 1 and "2 pages" in text and "unclear" in text, text)
        s.clear()
        r = b.run(job)
        equal("the next run looks once", (s.count("gate"), r.pending), (1, 7))
        s.clear()
        up[0] = False
        r = b.run(job)
        equal("when the pages are back there is nothing to lift", (s.count("gate"), r.outcomes, cli(tmp, "bot-check", "list")[1]), (8, {"ok": 8}, ""))
        check("no text of the page was kept", "tre humain" not in on_disk(tmp / "state"))


@test("4.3 #17 pages that differ, and pages between good ones, are not stopped")
def _(tmp):
    bare = lambda title: f'<html><head><title>Just a moment...</title></head><body><h1>{title}</h1></body></html>'
    names = ["Chaussures", "Bottes", "Sandales", "Pantoufles"]
    with Sites(shop=lambda n, p: Reply(body=bare(names[int(p[1:])]))) as s:
        r = Bench(tmp, "a", "as", per_group=1).run(web_job([f"{s.url['shop']}/{i}" for i in range(4)]))
        equal("four different pages with nothing but a heading under a title that waits", (s.count("shop"), r.outcomes), (4, {"not_verifiable": 4}))
    with Sites(shop=lambda n, p: Reply(body=bare("Vérifiez")) if int(p[1:]) % 2 else ok(n, p)) as s:
        r = Bench(tmp, "b", "bs", per_group=1).run(web_job([f"{s.url['shop']}/{i}" for i in range(8)]))
        equal("every other page", (s.count("shop"), r.outcomes), (8, {"not_verifiable": 4, "ok": 4}))
    with Sites(shop=lambda n, p: Reply(body=bare("Vérifiez"))) as s:
        b = Bench(tmp, "c", "cs", per_group=1)
        job = web_job(s.url["shop"] + "/1")
        b.run(job), b.run(job)
        equal("one page, looked at twice, is one page", [x.pages for x in b.state.suspects()], [1])
        forget(s.url["shop"] + "/1", b.storage, b.state)
        equal("and a deletion takes it along", b.state.suspects(), [])


# ---------------------------------------------------------------- older state

@test("incompatible corrections table is refused without adoption")
def _(tmp):
    gate = Gate(lambda n, p: Reply(500))
    with Sites(gate=gate) as s:
        b, job, label, c = held(tmp, s)
        gate.up = False
        correct(tmp, label, c.id)
        b.run(job)
        b.close()
        db = sqlite3.connect(tmp / "ps" / "state.sqlite")
        db.executescript("""
            CREATE TABLE old (id INTEGER PRIMARY KEY, check_id INTEGER NOT NULL UNIQUE, grp TEXT NOT NULL, job TEXT NOT NULL, target TEXT NOT NULL,
                reason TEXT NOT NULL, reference TEXT NOT NULL, recorded REAL NOT NULL, version TEXT NOT NULL, state TEXT NOT NULL, claimed REAL, result TEXT);
            INSERT INTO old SELECT id, check_id, grp, job, target, reason, reference, recorded, version, state, claimed, result FROM corrections;
            DROP TABLE corrections; ALTER TABLE old RENAME TO corrections;""")
        db.close()
        before = snapshot(tmp)
        raises("changed corrections schema", RuntimeError, lambda: Bench(tmp, "p", "ps"))
        check("old records untouched", snapshot(tmp) == before)


main()
