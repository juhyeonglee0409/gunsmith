"""Fake sites on loopback, one port each, and a log of every request that arrives. The log is the evidence.

They keep a connection open for the next request, as real servers do. A client that sends something again by
itself does so on such a connection, and only then can the log show it."""

from __future__ import annotations

import socket
import threading
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


@dataclass
class Reply:
    status: int = 200
    body: str = ""
    headers: dict = field(default_factory=dict)
    delay: float = 0.0
    drop: bool = False              # close the connection instead of answering
    raw: bytes | None = None        # sent as it is, instead of `body`


@dataclass(frozen=True)
class Hit:
    at: float
    site: str
    path: str
    status: int | None
    headers: dict
    connection: int = 0             # the port at the other end; the same for every request on one connection
    tick: float = field(default_factory=time.monotonic, compare=False)


class Sites:
    """sites = Sites(shop=lambda n, path: Reply(...)); `n` counts the requests to that site from 1."""

    def __init__(self, **behaviours):
        self.hits: list[Hit] = []
        self.peak: Counter = Counter()
        self._now: Counter = Counter()
        self._lock = threading.Lock()
        self._servers = {}
        self.url: dict[str, str] = {}
        for name, behaviour in behaviours.items():
            self.add(name, behaviour)

    def add(self, name, behaviour) -> str:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def answer(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode() if length else ""
                with outer._lock:
                    n = sum(h.site == name for h in outer.hits) + 1
                    hit = Hit(time.time(), name, self.path, None, dict(self.headers) | {"body": body}, self.client_address[1])
                    outer.hits.append(hit)
                    for key in (name, "all"):
                        outer._now[key] += 1
                        outer.peak[key] = max(outer.peak[key], outer._now[key])
                reply = behaviour(n, self.path)
                time.sleep(reply.delay)
                with outer._lock:
                    outer.hits[outer.hits.index(hit)] = replace(hit, status=None if reply.drop else reply.status)
                    for key in (name, "all"):
                        outer._now[key] -= 1
                if reply.drop:
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.close_connection = True
                    return
                data = reply.body.encode() if reply.raw is None else reply.raw
                self.send_response(reply.status)
                for key, value in ({"Content-Type": "text/html; charset=utf-8"} | reply.headers).items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = answer

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self._servers[name] = server
        self.url[name] = f"http://127.0.0.1:{server.server_port}"
        return self.url[name]

    def count(self, site: str, path: str | None = None) -> int:
        with self._lock:
            return sum(h.site == site and (path is None or h.path == path) for h in self.hits)

    def paths(self, site: str) -> list[str]:
        with self._lock:
            return [h.path for h in self.hits if h.site == site]

    def times(self, site: str) -> list[float]:
        with self._lock:
            return [h.at for h in self.hits if h.site == site]

    def gaps(self, site: str) -> list[float]:
        """Elapsed intervals between arrivals, independent of changes to wall time."""
        with self._lock:
            ticks = [h.tick for h in self.hits if h.site == site]
            return [b - a for a, b in zip(ticks, ticks[1:])]

    def clock_shift(self) -> float:
        """Maximum disagreement between wall and elapsed time over the arrival log."""
        with self._lock:
            offsets = [h.at - h.tick for h in self.hits]
            return max(offsets) - min(offsets) if offsets else 0.0

    def clear(self) -> None:
        with self._lock:
            self.hits.clear()

    def close(self) -> None:
        for server in self._servers.values():
            server.shutdown()
            server.server_close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


# ---------------------------------------------------------------- pages of the fixtures

def detail(title: str | None, extra: str = "") -> str:
    head = f"<h1>{title}</h1>" if title is not None else "<p>no heading</p>"
    return f"<html><head><title>shop</title></head><body>{head}{extra}</body></html>"


def listing(links, extra: str = "", title: str = "list") -> str:
    rows = "".join(f'<article><a href="{link}">x</a></article>' for link in links)
    return f'<html><head><title>{title}</title></head><body><main id="list">{rows}</main>{extra}</body></html>'
