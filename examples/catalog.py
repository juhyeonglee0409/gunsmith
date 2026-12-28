"""Run with the web extra installed. For example, use a fresh destination each time.

    python examples/catalog.py "$PWD/my-catalog" --case ok

Edit PRODUCTS to try your own synthetic list. Each ID must be unique. The
fixture only listens on loopback. Its port changes between invocations.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from contextlib import closing
from html import escape
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import TCPServer
from threading import Thread

from gunsmith_core.engines import Unavailable, choose, run_web_job
from gunsmith_core.envelope import ProjectStorage, read_records
from gunsmith_core.job import Grant
from gunsmith_core.policy import Tuning

PRODUCTS = [("ink-01", "Indigo ink"), ("ink-02", "Copper ink")]
REASONS = {"ok": None, "redirect": "redirect_out_of_scope", "missing": "missing_field", "empty": "verified_empty"}


def collect(storage, url, case, *, resume=None):
    # The caller authorizes this path prefix. The job cannot widen that grant.
    grant = Grant(scope=(url,), requests=2, pages=1, seconds=20, spend=0)
    job = {
        "version": 1, "project": "example", "job": "catalog", "capability": "http_list",
        "seeds": [url], "scope": [url], "revisit": "once", "limits": {"requests": 2, "spend": 0},
        "expected": {"fields": ["id", "name"], "count": 0 if case == "empty" else len(PRODUCTS),
                     "empty_ok": case == "empty"},
        # The container distinguishes an empty list from a selector mismatch.
        # Each article is one row. Use the stable ID as its identity.
        "options": {"list": "main", "rows": {"each": "article", "key": "id",
                                             "fields": {"id": "code", "name": "span"}}},
    }
    # To resume interrupted work, reuse this exact job (including port),
    # project, state and grant, passing resume=run_id while the server lives.
    # Restarting this script creates a different fixture and a fresh run.
    return run_web_job(job, grant, storage, resume=resume, ask=False, robots_txt_obey=False,
                       tuning=Tuning(overall=1, per_group=1, retries=0), may_contain_personal_data=False)


def inspect(report, case, paths):
    if report.output is None:
        raise SystemExit(f"Job did not start ({report.stop})")
    records = list(read_records(Path(report.output)))
    items = [r["data"] for r in records if r["type"] == "item"]
    target, = [r for r in records if r["type"] == "target"]
    print(f"{report.stop}, {report.requests} request(s), {report.pending} pending, {report.spent:g} spent")
    print(f"{target['outcome']} ({target['reason'] or 'complete'}), {len(items)} saved row(s)")
    if items:
        print(json.dumps(items[0], ensure_ascii=False))
    print(f"project/output/catalog/{report.run}.jsonl")
    # A drained queue can still have unresolved work. Check the target and data.
    expected = PRODUCTS[:-1] if case == "missing" else PRODUCTS if case == "ok" else []
    outcome = "not_verifiable" if case in ("missing", "redirect") else "ok"
    if (paths != ["/catalog/"] or report.requests != 1 or report.pending or report.spent
            or report.stop != "drained" or report.outcomes != {outcome: 1}
            or target["reason"] != REASONS[case] or items != [{"id": k, "name": v} for k, v in expected]):
        raise SystemExit("Unexpected catalog evidence. Inspect the output before using these rows.")


def exercise(root, case):
    paths = []

    class Page(BaseHTTPRequestHandler):
        timeout = 2

        def log_message(self, *args):
            pass

        def do_GET(self):
            paths.append(self.path)
            if case == "redirect":
                self.send_response(302)
                self.send_header("Location", "/outside/")  # The grant excludes this path.
                self.end_headers()
                return
            rows = []
            for i, (key, name) in enumerate([] if case == "empty" else PRODUCTS):
                field = "" if case == "missing" and i == len(PRODUCTS) - 1 else f"<span>{escape(name)}</span>"
                rows.append(f"<article><code>{escape(key)}</code>{field}</article>")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(f"<html><body><main>{''.join(rows)}</main></body></html>".encode())

    with TCPServer(("127.0.0.1", 0), Page) as server:
        url = f"http://127.0.0.1:{server.server_address[1]}/catalog/"
        worker = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            with closing(ProjectStorage(root / "project", state=root / "state")) as storage:
                report = collect(storage, url, case)
        finally:
            server.shutdown()
            worker.join()
    inspect(report, case, paths)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", metavar="NEW_ABSOLUTE_DIRECTORY", type=Path)
    parser.add_argument("--case", choices=list(REASONS), default="ok")
    args = parser.parse_args()
    root = args.root
    if not root.is_absolute() or root.resolve() != root or root.exists() or not root.parent.is_dir():
        parser.error("use a new resolved absolute directory under an existing parent")
    with tempfile.TemporaryDirectory() as home:
        # Standalone command. Ignore inherited proxies, credentials and state.
        os.environ.clear()
        os.environ.update(HOME=home, TMPDIR=home, NO_PROXY="*")
        try:
            choose("scrapling")
        except Unavailable:
            parser.error("install the matching web extra first")
        root.mkdir(mode=0o700)
        exercise(root, args.case)


if __name__ == "__main__":
    main()
