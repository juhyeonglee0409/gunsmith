"""A site over TLS that speaks HTTP/2 when the client offers it, as most sites do. It knows just enough of the
protocol to answer a page or to refuse a request, and it counts what arrives. Needs `openssl` for a certificate
of its own, made anew each time."""

from __future__ import annotations

import socket
import ssl
import struct
import subprocess
import threading
from pathlib import Path

PREFACE = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"
DATA, HEADERS, RST_STREAM, SETTINGS, GOAWAY = 0, 1, 3, 4, 7
REFUSED_STREAM, HTTP_1_1_REQUIRED = 7, 13


def _frame(kind: int, flags: int, stream: int, payload: bytes = b"") -> bytes:
    return struct.pack(">I", len(payload))[1:] + bytes((kind, flags)) + struct.pack(">I", stream) + payload


class Http2Site:
    """`behaviour(n)` for the nth request: page | refuse | goaway | http1. A refusal over HTTP/1.1 is a closed
    connection. `heard` holds the protocol of every request that arrived."""

    def __init__(self, folder: Path, behaviour, body: str = "<h1>T</h1>"):
        self.behaviour, self.body, self.heard = behaviour, body.encode(), []
        cert, key = folder / "cert.pem", folder / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=127.0.0.1", "-keyout", str(key), "-out", str(cert)],
                       check=True, capture_output=True, timeout=30)
        self._context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._context.load_cert_chain(cert, key)
        self._context.set_alpn_protocols(["h2", "http/1.1"])
        self._lock, self._open = threading.Lock(), True
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"https://127.0.0.1:{self._listener.getsockname()[1]}"
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while self._open:
            try:
                raw, _ = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(raw,), daemon=True).start()

    def _next(self, protocol: str) -> str:
        with self._lock:
            self.heard.append(protocol)
            return self.behaviour(len(self.heard))

    def _serve(self, raw: socket.socket) -> None:
        try:
            with self._context.wrap_socket(raw, server_side=True) as link:
                link.settimeout(5)
                (self._http2 if link.selected_alpn_protocol() == "h2" else self._http1)(link)
        except (OSError, EOFError):
            pass

    @staticmethod
    def _read(link, size: int) -> bytes:
        data = b""
        while len(data) < size:
            more = link.recv(size - len(data))
            if not more:
                raise EOFError
            data += more
        return data

    def _http1(self, link) -> None:
        data = b""
        while b"\r\n\r\n" not in data:
            more = link.recv(4096)
            if not more:
                return
            data += more
        if self._next("http/1.1") == "page":
            link.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: %d\r\n\r\n%s" % (len(self.body), self.body))

    def _http2(self, link) -> None:
        self._read(link, len(PREFACE))
        link.sendall(_frame(SETTINGS, 0, 0))
        while True:
            head = self._read(link, 9)
            size, kind, flags, stream = int.from_bytes(head[:3], "big"), head[3], head[4], int.from_bytes(head[5:], "big") & 0x7FFFFFFF
            self._read(link, size)
            if kind == SETTINGS and not flags & 1:
                link.sendall(_frame(SETTINGS, 1, 0))
            elif kind == HEADERS:
                does = self._next("h2")
                if does == "page":
                    link.sendall(_frame(HEADERS, 4, stream, b"\x88\x0f\x10\x09text/html") + _frame(DATA, 1, stream, self.body))
                elif does == "goaway":
                    link.sendall(_frame(GOAWAY, 0, 0, struct.pack(">II", 0, 0)))
                    return
                else:
                    link.sendall(_frame(RST_STREAM, 0, stream, struct.pack(">I", HTTP_1_1_REQUIRED if does == "http1" else REFUSED_STREAM)))

    def close(self) -> None:
        self._open = False
        self._listener.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
