"""Test connectors on the standard library. The extractor knows only the fixture pages. A job that names its own
selectors is read by `select`, which knows a tag, classes, ids and attributes, inside one another. It is no CSS engine."""

from __future__ import annotations

import http.client
import json
import re
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from gunsmith_core.connector import Answer, Connector, Evidence, Item, JobError, Target, read_signal
from gunsmith_core.keys import credential_group, normalize_url, site_group, tidy_url


class _Page(HTMLParser):
    def __init__(self, text: str):
        super().__init__()
        self.links, self.next, self.headings, self.rows, self.has_list = [], [], [], [], False
        self._article = self._h1 = 0
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.has_list |= attrs.get("id") == "list"
        self._article += tag == "article"
        self._h1 += tag == "h1"
        if tag == "h1":
            self.headings.append("")
        if tag == "a" and attrs.get("rel") == "next":
            self.next.append(attrs["href"])
        elif tag == "a" and self._article and attrs.get("href"):
            self.links.append(attrs["href"])
        if tag == "li" and "data-id" in attrs:
            self.rows.append({"id": attrs["data-id"], "title": attrs.get("data-title")})

    def handle_endtag(self, tag):
        self._article -= tag == "article"
        self._h1 -= tag == "h1"

    def handle_data(self, data):
        if self._h1 > 0:
            self.headings[-1] += data


PART = re.compile(r"(\*|[\w-]+)?((?:[.#][\w-]+|\[[\w-]+(?:=\"[^\"]*\")?\])*)")
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
TITLE = {"title": "h1::text"}
ROWS = {"each": "li[data-id]", "key": "id", "fields": {"id": "::attr(data-id)", "title": "::attr(data-title)"}}


class Node:
    def __init__(self, tag, attrs, parent=None):
        self.tag, self.attrs, self.parent, self.inside = tag, attrs, parent, []     # elements and texts, in their order

    def walk(self):
        yield self
        for one in self.inside:
            if isinstance(one, Node):
                yield from one.walk()

    def text(self) -> str:
        return " ".join(" ".join(t for node in self.walk() if node.tag not in {"script", "style"} for t in node.inside if isinstance(t, str)).split())


class _Tree(HTMLParser):
    def __init__(self, text: str):
        super().__init__()
        self.root = self.at = Node("html", {})
        self.feed(text)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag != "html":
            node = Node(tag, dict(attrs), self.at)
            self.at.inside.append(node)
            self.at = self.at if tag in VOID else node

    def handle_endtag(self, tag):
        at = self.at
        while at.parent is not None and at.tag != tag:
            at = at.parent
        self.at = at.parent or self.at

    def handle_data(self, data):
        self.at.inside.append(data)


def _fits(node: Node, part: str) -> bool:
    tag, marks = PART.fullmatch(part).groups()
    if tag not in {None, "*", node.tag}:
        return False
    for mark in re.findall(r"[.#][\w-]+|\[[^\]]+\]", marks):
        key, _, value = mark.strip("[]").partition("=")
        if mark[0] in ".#":
            if mark[1:] not in (node.attrs.get("class" if mark[0] == "." else "id") or "").split():
                return False
        elif key not in node.attrs or (value and node.attrs[key] != value.strip('"')):
            return False
    return True


def select(start: Node, css: str):
    """(element, what was read) for everything that the selector finds."""
    path, _, read = css.partition("::")
    *around, last = path.split() or ["*"]
    for node in start.walk():
        at, left = node.parent, list(around)
        while at is not None and left:
            if _fits(at, left[-1]):
                left.pop()
            at = at.parent
        if left or not _fits(node, last):
            continue
        value = node.attrs.get(read[5:-1]) if read.startswith("attr(") else next((t for t in node.inside if isinstance(t, str)), None) if read else node.text()
        if value is not None:
            yield node, value.strip() or None


def _join(answer, link):
    try:
        return urljoin(answer.url, tidy_url(link, answer.charset))
    except ValueError:
        return link


class FixtureWeb(Connector):
    """`http_list`: seeds are lists (option detail_links) or plain pages."""

    name = "fixture_urllib"
    version = "test"
    capabilities = frozenset({"http_list"})

    def __init__(self, secrets=None):
        self.secrets = secrets or {}

    def check_options(self, job):
        unknown = set(job.options) - {"detail_links", "detail_revisit", "fields", "list", "pagination", "rows"}
        if unknown:
            raise JobError("unsupported_option", ", ".join(sorted(unknown)))
        if job.options.get("pagination", "none") not in {"none", "next_link"}:
            raise JobError("unsupported_paging", str(job.options["pagination"]))

    def seeds(self, job):
        return [Target(url) for url in job.seeds]

    def limit_group(self, target):
        return site_group(target.url)

    def item_id(self, item, target):
        return [str(item.data["id"])] if "id" in item.data else [item.key] if isinstance(item, Row) else super().item_id(item, target)

    def fetch(self, target, url, timeout):
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def http_error_302(self, *_):               # before urllib looks at the address, which may be none
                return None
            http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
        try:
            with opener.open(url, timeout=timeout) as response:
                return Answer(url, response.status, dict(response.headers), response.read())
        except urllib.error.HTTPError as exc:
            return Answer(url, exc.code, dict(exc.headers), exc.read())
        except (TimeoutError, socket.timeout) as exc:
            return Answer(url, None, error="timeout")
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            return Answer(url, None, error="timeout" if isinstance(getattr(exc, "reason", None), TimeoutError) else "connection")

    def parse(self, job, target, answer):
        page = _Page(answer.text)
        o, lists = job.options, target.role in {"seed", "list"} and bool(job.options.get("detail_links") or job.options.get("rows"))
        if any(isinstance(o.get(name), dict) for name in ("fields", "rows")):
            yield from self._declared(job, lists, answer)
        elif lists:
            yield Evidence({"list_found": page.has_list})
            for row in page.rows:
                yield Item(row)
            for link in page.links:
                yield Target(_join(answer, link), job.options.get("detail_revisit", "once"))
            if o.get("pagination") == "next_link" and page.next:
                yield Evidence({"more": True})
                yield Target(_join(answer, page.next[0]), "every_run", "list")
        else:
            yield Item({"title": page.headings[0].strip() if page.headings else None})

    def _declared(self, job, lists, answer):
        """The same selectors as for the Scrapling connector."""
        root, o = _Tree(answer.text).root, job.options
        read = lambda start, fields: {name: next((value for _, value in select(start, css)), None) for name, css in fields.items()}
        if not lists:
            yield Item(read(root, o.get("fields", TITLE)))
            return
        yield Evidence({"list_found": any(True for _ in select(root, o.get("list", "#list")))})
        rows, links = ROWS if o.get("rows") is True else o.get("rows"), o.get("detail_links")
        for row, _ in select(root, rows["each"]) if rows else ():
            item = Item(read(row, rows["fields"]))
            yield item if "id" in rows["fields"] else Row(item.data, item.data.get(rows["key"]))
        links = "article a[href]" if links is True else links
        for _, address in select(root, links if "::" in links else links + "::attr(href)") if links else ():
            yield Target(_join(answer, address), o.get("detail_revisit", "once"))


@dataclass(frozen=True)
class Row(Item):
    key: str = ""


class OtherEngine(FixtureWeb):
    """A second transport with the same identities, so that a job can change engines."""

    name = "fixture_httpclient"

    def fetch(self, target, url, timeout):
        parts = urlsplit(url)
        connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)
        try:
            connection.request("GET", parts.path + (f"?{parts.query}" if parts.query else ""))
            response = connection.getresponse()
            return Answer(url, response.status, dict(response.getheaders()), response.read())
        except TimeoutError:
            return Answer(url, None, error="timeout")
        except (OSError, http.client.HTTPException):
            return Answer(url, None, error="connection")
        finally:
            connection.close()


class FixtureSearch(FixtureWeb):
    """`web_search` against a simulated provider that costs money. Found links are items and are not visited."""

    name = "fixture_search"
    capabilities = frozenset({"web_search"})
    content_types = ("application/json",)
    paid = True
    follow_redirects = False

    def __init__(self, key: str = "synthetic-search-key", alias: str = "main"):
        super().__init__({"search_key": key})
        self._key, self.alias = key, alias

    def check_options(self, job):
        if set(job.options) != {"query", "country", "language", "page", "pagination"} or job.options["pagination"] != "none":
            raise JobError("unsupported_option")

    def seeds(self, job):
        params = {name: job.options[name] for name in ("query", "country", "language", "page")}
        return [Target(url, params=params) for url in job.seeds]

    def limit_group(self, target):
        return credential_group("fixture-search", self.alias)

    def target_id(self, target):
        return [normalize_url(target.url), *(str(target.params[n]) for n in ("query", "country", "language", "page"))]

    def item_id(self, item, target):
        return [normalize_url(item.data["link"])]

    def signal(self, answer):
        return read_signal(answer, resource=False)

    def fetch(self, target, url, timeout):
        body = json.dumps({"q": target.params["query"], "gl": target.params["country"], "hl": target.params["language"],
                           "page": target.params["page"]}).encode()
        parts = urlsplit(url)
        connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)
        try:
            connection.request("POST", parts.path, body, {"X-API-KEY": self._key, "Content-Type": "application/json"})
            response = connection.getresponse()
            return Answer(url, response.status, dict(response.getheaders()), response.read())
        except TimeoutError:
            return Answer(url, None, error="timeout")
        except (OSError, http.client.HTTPException):
            return Answer(url, None, error="connection")
        finally:
            connection.close()

    def parse(self, job, target, answer):
        found = json.loads(answer.text).get("organic")
        yield Evidence({"list_found": isinstance(found, list)})
        for position, entry in enumerate(found or [], 1):
            yield Item({"link": entry.get("link"), "title": entry.get("title"), "position": position})
