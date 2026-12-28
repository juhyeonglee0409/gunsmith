"""B01 over HTTP/2: a server that refuses a request gets it once for each send that the core counted."""

from harness import check, equal, main, needs, test

needs("scrapling")

from bench import Bench, FakeClock, cli, web_job
from fake_http2 import Http2Site
from fixture_scrapling import FixtureScrapling
from gunsmith_core.connectors import web_scrapling

pages = lambda s, n: [f"{s.url}/{i}" for i in range(n)]
Real = web_scrapling.Request
web_scrapling.Request = lambda url, **more: Real(url, **more, verify=False)     # the certificate is made up


@test("B01 the made-up site speaks HTTP/2 to a client that may use it")
def _(tmp):
    import anyio
    from scrapling.fetchers import FetcherSession

    async def plain(url):
        async with FetcherSession(retries=1, follow_redirects=False, verify=False) as session:
            try:
                return (await session.get(url)).status
            except Exception as exc:                    # noqa: BLE001 - a refusal has no answer
                return type(exc).__name__
    with Http2Site(tmp, lambda n: "page") as s:
        equal("a page", (anyio.run(plain, s.url + "/a"), s.heard), (200, ["h2"]))
    with Http2Site(tmp, lambda n: "refuse") as s:
        anyio.run(plain, s.url + "/a")
        check("and Scrapling alone repeats what is refused", len(s.heard) > 1, s.heard)


@test("B01 #6 #11 arrivals are the counted sends, whatever the refusal")
def _(tmp):
    for number, does in enumerate(("refuse", "goaway", "http1")):
        with Http2Site(tmp, lambda n: does) as s:
            r = Bench(tmp, f"p{number}", f"s{number}", clock=FakeClock()).run(web_job(s.url + "/a", limits={"requests": 1}), FixtureScrapling())
            equal(f"{does}: a limit of one request", (len(s.heard), r.requests, r.stop), (1, 1, "request_limit"))
        with Http2Site(tmp, lambda n: does) as s:
            clock = FakeClock()
            r = Bench(tmp, f"q{number}", f"t{number}", clock=clock, delay=1.0).run(web_job(s.url + "/a"), FixtureScrapling())
            equal("  three tries, a delay apart", (len(s.heard), r.requests, r.outcomes, sum(clock.slept) >= 2.0), (3, 3, {"failed": 1}, True))
        with Http2Site(tmp, lambda n: does if n == 1 else "page") as s:
            r = Bench(tmp, f"r{number}", f"u{number}", clock=FakeClock()).run(web_job(pages(s, 3)), FixtureScrapling())
            equal("  refused once, then well", (len(s.heard), r.requests, r.outcomes), (4, 4, {"ok": 3}))


@test("B01 #18 one look of a correction is one arrival")
def _(tmp):
    asks = '<html><head><title>Verify</title></head><body><p>Please verify you are human</p><div class="g-recaptcha"></div></body></html>'
    does = ["page"]
    with Http2Site(tmp, lambda n: does[0], asks) as s:
        b = Bench(tmp, "p", "ps", per_group=1)
        job = web_job(pages(s, 3))
        b.run(job, FixtureScrapling())
        c = b.state.checks()[0]
        cli(tmp, "bot-check", "correct", s.url[8:], str(c.id), typed="a shop\nseen\nyes\n", state="ps")
        does[0] = "refuse"
        s.heard.clear()
        b.run(job, FixtureScrapling()), b.run(job, FixtureScrapling())
        equal("arrivals and result", (len(s.heard), b.state.corrections()[0].result), (1, "failed/connection"))


main()
