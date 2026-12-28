"""S5: web pages over HTTP, on Scrapling 0.5.4.

Scrapling brings the HTTP client, the parser and the loop. It decides nothing. Its spider gets a few empty
slots instead of a list of pages, and each slot asks the core for one permitted request at the moment
Scrapling is about to send. So nothing waits in Scrapling's queue that a block would have to call back.
No browser session is made here.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from importlib.metadata import version
from urllib.parse import urljoin

import anyio
from curl_cffi import CurlError, CurlHttpVersion, CurlOpt
from curl_cffi.requests import Response as CurlResponse
from protego import Protego
from scrapling.core.translator import css_to_xpath
from scrapling.fetchers import FetcherSession
from scrapling.parser import Selector
from scrapling.spiders import Request, Spider

from ..connector import Answer, Connector, Evidence, Item, JobError, Target
from ..keys import LimitGroup, site_group, tidy_url
from ..robots import DIRECTIVE, Rules

log = logging.getLogger("gunsmith_core")

MARK = "gunsmith"                       # in the meta of a request that the core permitted
SLOT = "http://slot.invalid/"           # a name that no resolver answers, should the guard ever be passed by
TIMED_OUT = 28                          # curl's own number
# libcurl sends a request again by itself, and tells nobody, in two cases: when a server hangs up on a connection
# that was used before, and when a server refuses it over HTTP/2, then five times and without a pause. On an
# HTTP/1.1 connection of its own a request goes out once. It costs a handshake for each.
ONE_SEND = {CurlOpt.FRESH_CONNECT: 1, CurlOpt.FORBID_REUSE: 1, CurlOpt.HTTP_VERSION: int(CurlHttpVersion.V1_1)}
OPTIONS = {"list", "detail_links", "detail_revisit", "fields", "rows", "pagination", "next_link"}


@dataclass(frozen=True)
class Row(Item):
    """An entry of a list. Its key, not the address of the list, is its identity."""
    key: str = ""


@dataclass(frozen=True)
class Options:
    fields: Mapping[str, str]
    container: str | None = None        # where the list is; the evidence that an empty one was seen
    links: str | None = None
    revisit: str = "once"
    each: str | None = None
    row_fields: Mapping[str, str] | None = None
    row_key: str | None = None
    next_link: str | None = None


def read_options(options: Mapping, expected: tuple[str, ...]) -> Options:
    """Everything is an exact CSS selector. One that is wrong is refused here, before anything is sent."""
    def css(value, name: str) -> str:
        try:
            css_to_xpath(value)
        except Exception as exc:                        # noqa: BLE001 - whatever the translator makes of it
            raise JobError("invalid_selector", f"{name}: {type(exc).__name__}") from exc
        return value

    def fields(value, name: str) -> dict[str, str]:
        if not isinstance(value, Mapping) or not value:
            raise JobError("invalid_job", f"option {name} names each field and its selector")
        lost = [f for f in expected if f not in value]
        if lost:
            raise JobError("invalid_job", f"option {name} has no selector for {', '.join(lost)}")
        return {str(field): css(selector, f"{name}.{field}") for field, selector in value.items()}

    unknown = set(options) - OPTIONS
    if unknown:
        raise JobError("unsupported_option", ", ".join(sorted(map(str, unknown))))
    paging = options.get("pagination", "none")
    if paging not in {"none", "next_link"}:
        raise JobError("unsupported_paging", str(paging))
    if options.get("detail_revisit", "once") not in {"once", "every_run"}:
        raise JobError("invalid_job", "option detail_revisit is once or every_run")
    links, rows = options.get("detail_links"), options.get("rows")
    if paging == "next_link" and not (links or rows):
        raise JobError("unsupported_paging", "only a list has a next page")
    if rows is not None and (not isinstance(rows, Mapping) or set(rows) != {"each", "key", "fields"} or rows["key"] not in (rows["fields"] or {})):
        raise JobError("invalid_job", "option rows needs each, fields, and key, which is one of the fields")
    return Options(
        fields=fields(options.get("fields"), "fields") if links or not rows else {},
        container=css(options["list"], "list") if "list" in options else None,
        links=css(links, "detail_links") if links else None, revisit=options.get("detail_revisit", "once"),
        each=css(rows["each"], "rows.each") if rows else None, row_fields=fields(rows["fields"], "rows.fields") if rows else None,
        row_key=rows["key"] if rows else None,
        next_link=css(options.get("next_link", 'a[rel~="next"]'), "next_link") if paging == "next_link" else None)


def robots_rules(text: str) -> Rules:
    """The literal group `*`, read by the parser that Scrapling uses. The longer interval counts."""
    text = text.removeprefix("\N{BYTE ORDER MARK}")
    if any(line.split("#")[0].strip() for line in text.splitlines()) and not DIRECTIVE.search(text):
        raise ValueError("this is no robots.txt")
    rules = Protego.parse(text)
    delay, rate = rules.crawl_delay("*"), rules.request_rate("*")
    times = [float(delay)] if delay is not None else []
    if rate is not None and rate.requests:
        times.append(rate.seconds / rate.requests)
    return Rules(lambda url: rules.can_fetch(url, "*"), max(times, default=None))


class ScraplingWeb(Connector):
    name = "web_scrapling"
    version = version("scrapling")
    capabilities = frozenset({"http_list"})
    robots_parser = staticmethod(robots_rules)

    def __init__(self, secrets: Mapping[str, str] | None = None):
        self.secrets = dict(secrets or {})

    def options(self, job) -> Options:
        return read_options(job.options, job.fields)

    def check_options(self, job) -> None:
        self.options(job)

    def seeds(self, job):
        return [Target(url) for url in job.seeds]

    def limit_group(self, target: Target) -> LimitGroup:
        return site_group(target.url)

    def item_id(self, item: Item, target: Target) -> list[str]:
        return [item.key] if isinstance(item, Row) else super().item_id(item, target)

    # ------------------------------------------------------------ reading

    def parse(self, job, target: Target, answer: Answer) -> Iterator[Item | Target | Evidence]:
        o = self.options(job)
        page = Selector(content=answer.text.encode("utf-8", "replace"), url=answer.url, encoding="utf-8", adaptive=False)
        if target.role not in {"seed", "list"} or not (o.links or o.each):
            yield Item({name: _value(page, css) for name, css in o.fields.items()})
            return
        if o.container:
            yield Evidence({"list_found": bool(_find(page, o.container))})
        for row in _find(page, o.each) if o.each else ():
            data = {name: _value(row, css) for name, css in o.row_fields.items()}
            yield Row(data, key=data[o.row_key] or "", identity_fields=(o.row_key,))
        for address in _addresses(page, o.links) if o.links else ():
            yield Target(_join(answer, address), o.revisit)
        if o.next_link:
            for address in _addresses(page, o.next_link)[:1]:
                yield Evidence({"more": True})
                yield Target(_join(answer, address), "every_run", "list")

    # ------------------------------------------------------------ sending

    def fetch(self, target, url, timeout):
        raise NotImplementedError("Scrapling has a loop of its own; see `drive`")

    def drive(self, run) -> None:
        loop = Loop(run)
        anyio.run(loop.work)
        if loop.failure is not None:
            raise loop.failure


def _find(node, css: str):
    """Exactly what the selector says. Never something that merely looks like it."""
    return node.css(css, adaptive=False, auto_save=False)


def _value(node, css: str) -> str | None:
    found = _find(node, css)
    if not found:
        return None
    first = found[0]
    text = str(first.get()) if "::" in css else str(first.get_all_text(separator=" "))
    return text.strip() or None


def _addresses(page, css: str) -> list[str]:
    found = [str(x.get()) if "::" in css else x.attrib.get("href") for x in _find(page, css)]
    return [str(address) for address in found if address]


def _join(answer: Answer, address: str) -> str:
    address = tidy_url(address, answer.charset)
    try:
        return urljoin(answer.url, address)
    except ValueError:                  # no address at all; the core counts it as a link that leads nowhere
        return address


class Over(Exception):
    """This slot has nothing left to do."""


class Quiet(logging.Handler):
    """Scrapling's own log names addresses. What it says goes to the core's log, without what is secret."""

    def __init__(self, scrub):
        super().__init__()
        self.scrub = scrub

    def emit(self, record: logging.LogRecord) -> None:
        log.debug("scrapling: %s", self.scrub.text(record.getMessage()))


class AsSent(CurlResponse):
    """An answer whose header values keep their bytes. By itself curl_cffi guesses a charset for them."""

    def __setattr__(self, name, value):
        if name == "headers":
            value.encoding = "latin-1"
        super().__setattr__(name, value)


class Loop(Spider):
    """One run of the core on Scrapling's spider."""

    name = "gunsmith"
    robots_txt_obey = False             # the core asks for robots.txt itself, once for everybody
    max_blocked_retries = 0             # and it decides about every repetition
    concurrent_requests_per_domain = 0
    download_delay = 0.0
    autothrottle_enabled = False
    logging_level = logging.CRITICAL    # until its own handlers are gone

    def __init__(self, run):
        # Twice as many slots as sends: Scrapling looks for a free one every 50 ms, and one is always ready.
        self.run, self.concurrent_requests = run, 2 * run.tuning.overall
        self.out: dict[object, tuple] = {}              # mark -> (work, permit), for everything that is on its way
        self.failure: Exception | None = None
        self.over = False
        self.changed = None
        super().__init__()
        self.logger.handlers[:] = [self._log_counter, Quiet(run.scrub)]
        self.logger.setLevel(logging.INFO)

    async def work(self) -> None:
        self.changed = anyio.Event()
        async for _ in self.stream():   # unlike `start` it leaves Ctrl+C to the caller
            pass
        lost = [work for work, _ in self.out.values()]
        if lost and self.failure is None and self.run.stop not in {"guard_missing", "guard_lost"}:
            self.run.distrust(lost, "guard_lost")

    # ------------------------------------------------------------ the guard

    def configure_sessions(self, manager) -> None:
        # By itself the session sends a failed request up to three times and follows redirects. It also drops an
        # answer whose charset it does not know; the core reads the bytes itself, so any known name will do.
        manager.add("default", FetcherSession(retries=1, follow_redirects=False, selector_config={"adaptive": False, "encoding": "utf-8"}))
        self._send, manager.fetch = manager.fetch, self.guarded

    async def start_requests(self):
        if vars(self._session_manager).get("fetch") != self.guarded or not self.one_send():
            self.run.distrust([], "guard_missing")
            return
        for number in range(self.concurrent_requests):
            yield Request(f"{SLOT}{number}", dont_filter=True)

    def one_send(self) -> bool:
        """Set it on the curl session, which Scrapling makes itself and has no option for. False when this
        Scrapling keeps it somewhere else; then nothing may be sent. The answers get their headers as sent."""
        session = getattr(getattr(self._session_manager.get("default"), "_client", None), "_async_curl_session", None)
        if not isinstance(getattr(session, "curl_options", None), dict) or not hasattr(session, "response_class"):
            return False
        session.curl_options.update(ONE_SEND)
        session.response_class = AsSent
        return True

    async def guarded(self, request):
        """The last point before a send. The core says what goes out, if anything does."""
        while True:
            work, permit, url = await self.permitted()
            mark = object()
            self.out[mark] = (work, permit)
            try:
                return await self._send(Request(url, sid=request.sid, meta={MARK: mark}, timeout=self.run.timeout()))
            except CurlError as exc:                    # nothing came back, or not all of it
                late = getattr(exc, "code", None) == TIMED_OUT
                self.heard(mark, Answer(url, None, error="timeout" if late else "connection"))
            except Exception as exc:                    # noqa: BLE001 - a fault in here, not on the network
                self.heard(mark, Fault(exc))

    async def permitted(self):
        run = self.run
        while not self.over and self.failure is None:
            ready = run.dispatch(1)
            if ready:
                self.wake()                             # there may be one for the next slot as well
                return ready[0]
            if self.out:
                with anyio.move_on_after(run.wake_in()):
                    await self.changed.wait()
            elif not run.idle() and not run.after_questions():
                self.over = True
                self.wake()
        raise Over

    def wake(self) -> None:
        changed, self.changed = self.changed, anyio.Event()
        changed.set()

    def heard(self, mark, result) -> None:
        work, permit = self.out.pop(mark)
        try:
            if self.run.policy.across_runs:
                # Scrapling has no pre-write notification. For a paced handoff,
                # count the interval from receipt while Core still owns the group.
                self.run.policy.leaving(permit, True)
            self.run.handle(work, permit, result)
        except Exception as exc:                        # noqa: BLE001 - Scrapling would log it and go on
            self.failure = self.failure or exc
        self.wake()

    def lost(self) -> None:
        """An answer to something that the core never permitted. The rules are not in force any more."""
        if self.run.stop != "guard_lost":
            self.run.distrust([work for work, _ in self.out.values()], "guard_lost")
            self.out.clear()
        self.over = True
        self.wake()

    # ------------------------------------------------------------ what Scrapling calls

    async def is_blocked(self, response) -> bool:
        """Runs for every answer. What it means is for the core to say; here only the mark is looked at."""
        if response.request.meta.get(MARK) not in self.out:
            self.lost()
        return False

    async def parse(self, response):
        mark = response.request.meta.get(MARK)
        if mark in self.out:
            self.heard(mark, Answer(response.url, response.status, dict(response.headers), response.body))
            yield Request(f"{SLOT}{id(mark)}", dont_filter=True)

    async def on_error(self, request, error: Exception) -> None:
        if not isinstance(error, Over):
            if request.meta.get(MARK) not in self.out:
                self.lost()
            else:
                self.failure = self.failure or error
                self.wake()


class Fault:
    """A failed send that says nothing about the site, in the form that the core takes from a worker."""

    def __init__(self, error: Exception):
        self.error = error

    def result(self):
        raise self.error
