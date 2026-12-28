"""What a connector has to provide, and how an answer is read. The core brings no transport."""

from __future__ import annotations

import codecs
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import cached_property

from .checks import classify
from .keys import READ_AS, LimitGroup, normalize_url
from .outcomes import Signal


# Codecs of Python that no page is written in. A browser does not know these names either.
NO_CHARSET = {"undefined", "idna", "punycode", "unicode-escape", "raw-unicode-escape", "unicode_escape", "raw_unicode_escape", "utf-7"}
FAR = 253_402_214_400.0         # 9999-12-31, the last day that can be written down
WATCH: ContextVar[Callable[[bool], None] | None] = ContextVar("watch", default=None)    # who wants to know, during one `fetch`


def leaving(gone: bool) -> None:
    """For the `fetch` of a connector that is `paced_across_runs`: the request leaves now, or it is gone."""
    watch = WATCH.get()
    if watch is not None:
        watch(gone)


class JobError(ValueError):
    """A job that is refused before anything is sent."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason, self.detail = reason, detail


@dataclass(frozen=True)
class Target:
    """One thing to fetch. `params` holds what the URL does not say, such as a search query."""
    url: str
    revisit: str = "once"                               # once | every_run
    role: str = "detail"                                # seed | list | detail; the core also has robots
    params: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class Item:
    data: Mapping[str, object]
    # Identity fields are mandatory even when the caller only asks for other fields.
    identity_fields: tuple[str, ...] = field(default=(), kw_only=True)


@dataclass(frozen=True)
class Evidence:
    """Facts about the page itself: `list_found` (the expected list is there, even if it is empty),
    `more` (it goes on elsewhere), `count` (how many entries it says it has). What it says is recorded as
    reported; only what was read from it counts as found."""
    facts: Mapping[str, object]


@dataclass(frozen=True)
class Answer:
    """`status` is None when no answer arrived; `error` then says timeout or connection. A header value has one
    character for each byte that came (Latin-1), as `http.client` gives it: a redirect may hold any charset."""
    url: str
    status: int | None
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""
    error: str | None = None

    def header(self, name: str) -> str | None:
        return next((v for k, v in self.headers.items() if k.lower() == name.lower()), None)

    @cached_property
    def charset(self) -> str:
        """As the answer says, in its header or else in the page itself. A name that means nothing to Python
        is passed over. Found once: a page may ask for it with every link."""
        said = (re.search(r"charset=[\"']?([\w-]+)", self.header("content-type") or "", re.I),
                re.search(rb"<meta[^>]{0,200}?charset=[\"']?\s*([\w-]+)", self.body[:2048], re.I))
        names = [m.group(1) if isinstance(m.group(1), str) else m.group(1).decode("ascii", "replace") for m in said if m]
        for name in ("utf-8-sig",) if self.body.startswith(b"\xef\xbb\xbf") else (*names, "utf-8"):
            try:
                known = codecs.lookup(name).name
                if known not in NO_CHARSET:
                    name = READ_AS.get(known, name)
                    self.body[:1].decode(name, errors="replace")        # some names are codecs, but not for text
                    return name
            except (LookupError, ValueError):
                continue
        return "utf-8"

    @property
    def text(self) -> str:
        return self.body.decode(self.charset, errors="replace")


@dataclass(frozen=True)
class Heard:
    signal: Signal
    reason: str | None = None
    kind: str | None = None                             # passive | interactive, for a bot check
    evidence: Mapping[str, object] = field(default_factory=dict)


class Connector:
    """Base class. `fetch`, `parse`, `check_options`, `seeds` and `limit_group` have no default."""

    name = "connector"
    version: str | None = None
    capabilities: frozenset[str] = frozenset()
    content_types: tuple[str, ...] = ("text/html", "application/xhtml+xml")
    paid = False                    # the caller then states the cost of one request
    minimum_delay = 0.0             # a caller may extend a connector's interval, never shorten it
    paced_across_runs = False       # the distance to the latest send of the group holds for every run; see `leaving`
    diagnostic_only = False         # success describes a source and cannot establish recovery of its content
    follow_redirects = True         # by the core, one checked send at a time; never by the transport
    login: tuple[str, str] | None = None                # (site, account), when a confirmation is needed
    secrets: Mapping[str, str] = {}                     # alias -> value, so that nothing written holds them
    pass_step = None                # called once after an approved bot check. No v0.1 connector has one
    drive = None                    # drive(run), for an engine with a loop of its own; `fetch` is then not used
    robots_parser = None            # text -> Rules, when the engine brings one; it raises on what is no robots.txt

    def check_options(self, job) -> None:
        """Raise JobError for an option or a kind of paging that is not supported."""
        raise NotImplementedError

    def seeds(self, job) -> Iterable[Target]:
        raise NotImplementedError

    def limit_group(self, target: Target) -> LimitGroup:
        raise NotImplementedError

    def fetch(self, target: Target, url: str, timeout: float) -> Answer:
        """Exactly one send. No retry and no redirect. Transport errors become an Answer."""
        raise NotImplementedError

    def parse(self, job, target: Target, answer: Answer) -> Iterator[Item | Target | Evidence]:
        raise NotImplementedError

    def target_id(self, target: Target) -> list[str]:
        return [normalize_url(target.url)]

    def item_id(self, item: Item, target: Target) -> list[str]:
        """A stable identity. A page that yields one item is identified by its own address."""
        return [normalize_url(target.url)]

    def content_type(self, answer: Answer) -> str | None:
        """What the answer says it is. A connector that knows better, from its provider's documentation for
        example, may say so here. None: unknown, and then nothing on the page counts as verified."""
        return (answer.header("content-type") or "").split(";")[0].strip().lower() or None

    def signal(self, answer: Answer) -> Heard:
        return read_signal(answer)


def read_signal(answer: Answer, *, resource: bool = True) -> Heard:
    """The order of section 2.4: check evidence, rate signals, refusals, then the rest. An `ok` is provisional:
    the core has still to see whether the answer holds what the job asked for. `resource` is False for a service
    endpoint, where a 404 says nothing about an item."""
    if answer.status is None:
        return Heard(Signal.SERVER_ERROR, answer.error or "connection")
    check = classify(answer.headers, answer.text)
    if check:
        return Heard(Signal.BOT_CHECK, f"bot_check_{check.kind}", check.kind, check.evidence)
    status = answer.status
    if status in {429, 503}:
        return Heard(Signal.RATE_LIMITED, "rate_limited")
    if status in {401, 403, 407, 451}:
        return Heard(Signal.BLOCKED, "refused")
    if status in {404, 410} and resource:
        return Heard(Signal.ABSENT, "not_found")
    if 400 <= status < 500:
        return Heard(Signal.CLIENT_ERROR, "client_error")
    if status >= 500:
        return Heard(Signal.SERVER_ERROR, "server_error")
    if 300 <= status < 400:
        return Heard(Signal.REDIRECT, "redirect")
    return Heard(Signal.OK)


def resume_time(answer: Answer, now: float) -> float | None:
    """Retry-After as a wall-clock time: seconds from now, or an HTTP date. None when absent or unreadable."""
    value = (answer.header("retry-after") or "").strip()
    if re.fullmatch(r"\d+(\.\d+)?", value):
        return min(now + float(value), FAR)
    try:
        at = parsedate_to_datetime(value)
        return min(max(now, (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).timestamp()), FAR)
    except (TypeError, ValueError, OverflowError):
        return None


def stamp(at: float) -> str:
    """Never fails: the shared state may hold a time from an older version that no calendar has."""
    at = min(max(at, 0.0), FAR)
    return datetime.fromtimestamp(at, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
