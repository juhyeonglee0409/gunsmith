"""A loopback catalog, a lost response and a restart of the same Core job."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import TCPServer
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

from . import __version__
from ._demo_check import verify
from .connector import Answer, Connector, Evidence, Item, Target
from .engines import Unavailable, choose, run_web_job
from .envelope import ProjectStorage
from .job import Grant
from .keys import site_group
from .policy import Tuning
from .runner import run_job

HOST = "127.0.0.1"


class _Fixture(Connector):
    """Only for the ten generated pages. No inputs from the command line."""

    name = "demo_fixture"
    capabilities = frozenset({"http_list"})

    def check_options(self, job):
        if job.options:
            raise ValueError("fixture options are fixed")

    def seeds(self, job):
        return [Target(job.seeds[0])]

    def limit_group(self, target):
        return site_group(target.url)

    def fetch(self, target, url, timeout):
        parsed = urlsplit(url)
        with closing(HTTPConnection(HOST, parsed.port, timeout=timeout)) as client:
            client.request("GET", parsed.path)
            with client.getresponse() as response:
                return Answer(url, response.status, dict(response.getheaders()), response.read())

    def parse(self, job, target, answer):
        html = ElementTree.fromstring(answer.body)
        yield Evidence({"list_found": html.find(".//main") is not None})
        for row in html.findall(".//article"):
            yield Item({"id": row.findtext("code"), "name": row.findtext("span")})
        link = html.find(".//a[@rel='next']")
        if link is not None:
            yield Evidence({"more": True})
            yield Target(urljoin(answer.url, link.attrib["href"]), "every_run", "list")

    def item_id(self, item, target):
        return [item.data["id"]]


def _worker(web: bool, port: int, resume: str | None) -> int:
    if not port:  # Probe the exact interpreter and environment before opening a server.
        try:
            choose("scrapling")
        except Unavailable:
            return 2
        return 0

    scope = f"http://{HOST}:{port}/catalog/"
    grant = Grant((scope,), requests=11, pages=10, seconds=60, spend=0)
    job = {
        "version": 1, "project": "demo", "job": "catalog", "capability": "http_list",
        "seeds": [scope + "1"], "scope": [scope], "revisit": "once",
        "limits": {"requests": 11, "pages": 10, "spend": 0},
        "expected": {"fields": ["id", "name"], "count": None, "empty_ok": False},
        "options": {"list": "main", "pagination": "next_link",
                    "rows": {"each": "article", "key": "id", "fields": {"id": "code", "name": "span"}}} if web else {},
    }
    options = dict(tuning=Tuning(delay=1, retries=1, overall=1, per_group=1), resume=resume,
                   ask=False, robots_txt_obey=False, may_contain_personal_data=False)
    root = Path.cwd()
    with closing(ProjectStorage(root / "project", state=root / "state")) as storage:
        if web:
            report = run_web_job(job, grant, storage, web_engine="scrapling", **options)
        else:
            report = run_job(job, grant, _Fixture(), storage, **options)
    return 0 if report.stop == "drained" and report.run == resume else 1


def _launch(root: Path, web: bool, port: int = 0, resume: str | None = None) -> subprocess.Popen:
    module = Path(__file__).resolve()
    src = module.parents[1]
    bootstrap = ""
    if src.name == "src" and (src.parent / "pyproject.toml").is_file():
        # Source tests only. Installed workers use their interpreter's own packages.
        bootstrap = f"sys.path.insert(0, {str(src)!r}); "
    code = ("import sys, pathlib; " + bootstrap + "from gunsmith_core import demo; "
            f"same = pathlib.Path(demo.__file__).resolve() == pathlib.Path({str(module)!r}); "
            f"sys.exit(demo._worker({web!r}, {port!r}, {resume!r}) if same else 3)")
    flags = "-IBS" if sys.flags.no_site else "-IB"
    return subprocess.Popen([sys.executable, flags, "-c", code], cwd=root, env=dict(os.environ),
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True)


class _Page(BaseHTTPRequestHandler):
    timeout = 2

    def log_message(self, *args):
        pass

    def do_GET(self):
        page = self.server.receive(self.path)
        if page is None:  # The first request for page seven never gets its response.
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)


class _Catalog(TCPServer):
    # TCPServer binds the numeric address without a hostname lookup.
    timeout = 0.05

    def __init__(self, root: Path):
        self.root = root
        ids = [f"sku-{n:03d}" for n in range(1, 101)]
        (root / "expected.json").write_text(json.dumps(ids) + "\n", encoding="utf-8")
        self.pages = {}
        for n in range(1, 11):
            rows = "".join(f"<article><code>{ids[i]}</code><span>Tile {i + 1:03d}</span></article>"
                           for i in range(10 * (n - 1), 10 * n))
            link = f'<a rel="next" href="/catalog/{n + 1}">Next</a>' if n < 10 else ""
            self.pages[f"/catalog/{n}"] = f"<html><body><main>{rows}</main>{link}</body></html>".encode()
        self.checkpoint = None
        super().__init__((HOST, 0), _Page)

    def handle_error(self, request, client_address):
        raise  # Fail the demo instead of printing server tracebacks and continuing.

    def receive(self, path: str) -> bytes | None:
        tick = time.monotonic_ns()
        if path not in self.pages:
            raise ValueError("unexpected request")
        page = int(path.rsplit("/", 1)[1])
        held = page == 7 and self.checkpoint is None
        with (self.root / "arrivals.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps({"page": page, "monotonic_ns": tick, "held": held}) + "\n")
            log.flush()
            os.fsync(log.fileno())
        if not held:
            return self.pages[path]

        # No timer or sleep decides when to kill. Check both stores with the
        # seventh request open, then again with no writer left.
        before = verify(self.root, complete=False)
        self.worker.kill()
        if self.worker.wait(timeout=5) != -signal.SIGKILL:
            raise ValueError("unexpected worker exit")
        self.checkpoint = verify(self.root, complete=False)
        if self.checkpoint != before:
            raise ValueError("checkpoint changed on exit")
        print(f"Stopped at page {page}: {before['rows']} durable rows, {before['missing']} outstanding IDs, "
              f"{before['pending']} pending target.", flush=True)
        return None

    def stage(self, web: bool, check_cancel) -> None:
        resume = self.checkpoint["run"] if self.checkpoint else None
        self.worker = _launch(self.root, web, self.server_address[1], resume)
        deadline = time.monotonic() + 75
        try:
            while self.worker.poll() is None:
                check_cancel()
                if time.monotonic() >= deadline:
                    raise TimeoutError("worker deadline")
                self.handle_request()
            if not self.checkpoint or (resume and self.worker.returncode):
                raise ValueError("worker exited without completing this stage")
        finally:
            if self.worker.poll() is None:
                self.worker.kill()
            self.worker.wait()


@contextmanager
def _isolated(home: Path, root: Path):
    # This is a single-threaded CLI. Restore the calling environment on all exits.
    old = dict(os.environ)
    previous = {}
    cancelled = False

    def cancel(*_):
        nonlocal cancelled
        cancelled = True

    def check_cancel():
        if cancelled:
            raise KeyboardInterrupt

    try:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            previous[sig] = signal.signal(sig, cancel)
        os.environ.clear()
        os.environ.update(HOME=str(home), TMPDIR=str(home), NO_PROXY="*", GUNSMITH_PUBLIC_STATE_DIR=str(root / "state"))
        yield check_cancel
    finally:
        os.environ.clear()
        os.environ.update(old)
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _run(web: bool, keep: Path | None, home: Path) -> int:
    root = keep or home / "demo"
    with _isolated(home, root) as check_cancel:
        if web:
            with _launch(home, True) as probe:
                try:
                    status = probe.wait(timeout=30)
                finally:
                    if probe.poll() is None:
                        probe.kill()
            check_cancel()
            if status:
                print(f"Web engine unavailable. Install gunsmith-core[web]=={__version__} "
                      "from your approved package source. No requests sent.", file=sys.stderr)
                return 2
        root.mkdir(mode=0o700)
        created = root.lstat()
        try:
            if root.resolve() != root:
                raise ValueError("unresolved directory")
            engine = "scrapling" if web else "demo_fixture"
            print(f"Local catalog ({engine}). Waiting for page 7...", flush=True)
            with _Catalog(root) as server:
                server.stage(web, check_cancel)
                check_cancel()
                server.stage(web, check_cancel)
            check_cancel()
            result = verify(root)
            if result["run"] != server.checkpoint["run"] or result["engine"] != engine:
                raise ValueError("run or engine mismatch")
            summary = result | {"checkpoint": server.checkpoint}
            (root / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
            print(f"Resumed: {result['requests']} requests for {result['pages']} pages. "
                  f"Repeated page {result['repeated_pages'][0]} after {result['retry_gap_ns'] / 1e9:.3f} s.")
            print(f"Verified: {result['distinct']} distinct IDs, {result['missing']} missing, "
                  f"{result['unexpected']} unexpected, {result['duplicates']} duplicate rows, "
                  f"{result['pending']} pending targets, {result['spent']} spent.")
            if keep:
                print("Saved expected.json, arrivals.jsonl, project/, state/ and summary.json.")
            return 0
        except BaseException:
            if keep and root.exists() and os.path.samestat(created, root.lstat()):
                shutil.rmtree(root)
            raise


def main(web: bool, keep: Path | None) -> int:
    """Run before any ordinary operator state is opened."""
    if os.name != "posix":
        print("The demo requires POSIX process and file locks.", file=sys.stderr)
        return 2
    try:
        if keep is not None and (not keep.is_absolute() or keep.resolve() != keep
                                 or keep.exists() or not keep.parent.is_dir()):
            print("--keep requires a new absolute, resolved directory under an existing parent.", file=sys.stderr)
            return 2
        with tempfile.TemporaryDirectory(prefix="gunsmith-") as tmp:
            return _run(web, keep, Path(tmp).resolve())
    except KeyboardInterrupt:
        print("Demo interrupted.", file=sys.stderr)
        return 130
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        print("Demo failed. Check local loopback access, the Python environment and directory permissions.",
              file=sys.stderr)
        return 1
