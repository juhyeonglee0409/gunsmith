"""Which engine fetches web pages. One is chosen before the first send, and nothing changes it during a run.

A job cannot name an engine, and neither can a page. When the chosen one is not there, the run does not
start: another engine is never put in its place, because its answers could mean something else.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Mapping

from .connector import Connector
from .envelope import ProjectStorage
from .job import Grant
from .runner import Report, run_job
from .secrets import Scrubber

DEFAULT, RESERVE = "scrapling", "scrapy"
BUILT_IN = {DEFAULT: ("gunsmith_core.connectors.web_scrapling", "ScraplingWeb")}

Factory = Callable[[Mapping[str, str]], Connector]


class Unavailable(LookupError):
    def __init__(self, reason: str, detail: str):
        super().__init__(f"{reason}: {detail}")
        self.reason, self.detail = reason, detail


def choose(web_engine: str | None = None, adapters: Mapping[str, Factory] | None = None) -> tuple[str, Factory, str]:
    """(name, factory, why it was chosen). `adapters` registers an implementation for a name that is known;
    the reserve has none of its own yet."""
    name = DEFAULT if web_engine is None else web_engine
    if name not in {DEFAULT, RESERVE}:
        raise Unavailable("unsupported_engine", f"{name!r} is no web engine; there are {DEFAULT} and {RESERVE}")
    why = "default" if web_engine is None else "chosen by the caller"
    if adapters and name in adapters:
        return name, adapters[name], why
    if name not in BUILT_IN:
        raise Unavailable("engine_unavailable", f"{name} has no adapter here")
    module, attribute = BUILT_IN[name]
    try:
        return name, getattr(importlib.import_module(module), attribute), why
    except ImportError as exc:
        raise Unavailable("engine_unavailable", f"{name} is not installed: {exc.name or exc}") from exc


def run_web_job(data: Mapping, grant: Grant, storage: ProjectStorage, *, web_engine: str | None = None,
                adapters: Mapping[str, Factory] | None = None, secrets: Mapping[str, str] | None = None, **more) -> Report:
    """`run_job` for web pages. `web_engine` belongs to the caller's configuration. The rest goes to `run_job`."""
    try:
        name, factory, why = choose(web_engine, adapters)
    except Unavailable as exc:
        resume, seeds = more.get("resume"), data.get("seeds") if isinstance(data, Mapping) else None
        waiting = len(storage.ledger.pending(resume)) if resume else len(seeds) if isinstance(seeds, list) else 0
        return Report(resume, exc.reason, Scrubber(secrets or {}).text(exc.detail), pending=waiting)
    connector = factory(dict(secrets or {}))
    return run_job(data, grant, connector, storage, secrets=secrets, engine={"name": name, "version": connector.version, "selected": why}, **more)
