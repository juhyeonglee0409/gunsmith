"""Cross-run pacing for an opt-in HTTP diagnostic handing work to a second stage."""

from harness import equal, main, needs, test

needs("scrapling")

from bench import Bench, FakeClock, web_job
from fake_sites import Reply, Sites, detail
from fixture_scrapling import FixtureScrapling
from gunsmith_core.keys import site_group


class Paced(FixtureScrapling):
    paced_across_runs = True


@test("S5: a paced diagnostic counts from the answer, including connection loss")
def _(tmp):
    for code in (200, 404, None):
        arrivals = []
        clock = FakeClock()

        def serve(n, path):
            arrivals.append((path, clock.time()))
            if n == 1:
                # The original reservation is already older than the minimum delay.
                clock.sleep(7)
                return Reply(status=code or 200, body=detail("First"), drop=code is None)
            return Reply(body=detail("Second"))

        with Sites(shop=serve) as sites:
            url = sites.url["shop"]
            root = tmp / str(code)
            b = Bench(root, clock=clock, retries=0, delay=3)
            first = b.run(web_job(url + "/one", job="first"), Paced())
            gid = site_group(url).id
            equal(f"{code} one request only", first.requests, 1)
            equal(f"{code} response time retained", tuple(b.state.pace(gid)), (arrivals[0][1] + 7, 3))
            b.close()
            expected = clock.time() + 3
            clock = FakeClock(at=clock.time() + 1)
            b = Bench(root, clock=clock, delay=1)
            second = b.run(web_job(url + "/two", job="second"), Paced())
            equal(f"{code} later arrival obeys the remaining interval", arrivals[-1][1], expected)
            equal(f"{code} two jobs, two arrivals", sites.paths("shop"), ["/one", "/two"])
            equal(f"{code} second succeeds", second.outcomes, {"ok": 1})
            b.close()


@test("S5: ordinary web tasks retain per-run pacing")
def _(tmp):
    with Sites(shop=lambda *_: Reply(body=detail("Item"))) as sites:
        url = sites.url["shop"]
        b = Bench(tmp, clock=FakeClock(), delay=1)
        b.run(web_job(url + "/one"), FixtureScrapling())
        equal("ordinary S5 does not opt in", b.state.pace(site_group(url).id), None)
        b.close()


if __name__ == "__main__":
    main()
