"""The general web pacing control uses the ordinary per-run policy."""

from harness import equal, main, test
from bench import Bench, FakeClock, web_job
from fake_sites import Reply, Sites, detail
from gunsmith_core.policy import Tuning


@test("Two clean jobs on one site keep independent pacing clocks")
def _(tmp):
    with Sites(shop=lambda n, p: Reply(body=detail("T"))) as s:
        b = Bench(tmp, clock=FakeClock(1000.0))
        for name in ("one", "two"):
            result = b.run(web_job(s.url["shop"] + "/0", job=name), tuning=Tuning())
            equal(name, (result.requests, result.outcomes), (1, {"ok": 1}))
        equal("no cross-job sleep", (b.clock.slept, s.count("shop")), ([], 2))
        b.close()


if __name__ == "__main__":
    main()
