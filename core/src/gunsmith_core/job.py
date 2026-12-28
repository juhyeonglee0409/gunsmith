"""The version 1 job format, and the grant that a caller gives with it. A job only narrows a grant."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field

from .connector import Connector, JobError
from .keys import BadUrl, Scope, digest

VERSION = 1
FIELDS = {"version", "project", "job", "capability", "seeds", "scope", "revisit", "limits", "expected", "options"}
REVISIT = ("once", "every_run")


def micros(amount: float | int | str) -> int:
    """Money in millionths of a unit, so that sums are exact."""
    try:
        value = round(float(amount) * 1_000_000)
    except (TypeError, ValueError, OverflowError):
        raise JobError("invalid_job", "a cost or a spending limit is not a number") from None
    if value < 0 or isinstance(amount, bool):
        raise JobError("invalid_job", "a cost or a spending limit is not zero or more")
    return value


@dataclass(frozen=True)
class Grant:
    """What the caller authorizes. Without a scope nothing starts. `spend` None means that no money was granted."""
    scope: tuple[str, ...]
    requests: int = 500
    pages: int | None = None
    seconds: float = 3600.0
    spend: float | None = None
    cost_per_request: float | None = None


@dataclass(frozen=True, kw_only=True)
class SharedGrant(Grant):
    """One caller-issued request and page allowance for named jobs in one project ledger.

    Reuse the same non-secret reference on every stage and restart. Seconds still
    bound each run and money still requires the independent cost confirmation.
    """
    reference: str
    project: str
    jobs: tuple[str, ...]

    def binding(self, job: Job) -> dict:
        if not isinstance(self.reference, str) or not self.reference.strip() or self.reference != self.reference.strip():
            raise JobError("invalid_job", "invalid shared grant reference")
        if (not isinstance(self.jobs, tuple) or not self.jobs
                or not all(isinstance(name, str) and name.strip() for name in self.jobs)
                or not isinstance(self.scope, tuple) or not all(isinstance(url, str) for url in self.scope)):
            raise JobError("invalid_job", "shared jobs and scope must be tuples of names and URLs")
        if self.project != job.project or job.job not in self.jobs:
            raise JobError("scope_exceeds_grant", "project or job outside shared grant")
        # Only digests and numeric ceilings enter the ledger. Per-job limits can narrow
        # these ceilings without changing the caller's terms.
        pages = self.requests if self.pages is None else self.pages
        terms = json.dumps([sorted(set(self.jobs)), sorted(set(self.scope)), self.requests, pages,
                            self.seconds, self.spend, self.cost_per_request], separators=(",", ":"))
        return {"key": digest("request-pool", "", "", self.reference),
                "terms": digest("pool-terms", self.project, "", terms),
                "requests": self.requests, "pages": pages}


@dataclass(frozen=True)
class Job:
    project: str
    job: str
    capability: str
    seeds: tuple[str, ...]
    scope: Scope
    revisit: str
    limits: dict                # requests, pages, seconds, spend: the smaller of the job and the grant
    fields: tuple[str, ...]
    count: int | None
    empty_ok: bool
    options: Mapping
    fingerprint: str = field(repr=False, default="")

    @property
    def expected(self) -> dict:
        return {"fields": list(self.fields), "count": self.count, "empty_ok": self.empty_ok}


def _positive(value, name: str, kind=(int, float)):
    if isinstance(value, bool) or not isinstance(value, kind) or not 0 < value < math.inf:     # NaN is in no range
        raise JobError("invalid_job", f"{name} must be a positive number")
    return value


def read_job(data: Mapping, grant: Grant, connector: Connector) -> Job:
    """Check everything that can be checked before a send."""
    if not isinstance(data, Mapping):
        raise JobError("invalid_job", "a job is an object")
    if data.get("version") != VERSION:
        raise JobError("unsupported_version", repr(data.get("version")))
    unknown, missing = set(data) - FIELDS, FIELDS - set(data)
    if unknown or missing:
        raise JobError("invalid_job", f"unknown fields {sorted(unknown)}, missing fields {sorted(missing)}")
    for name in ("project", "job"):
        if not isinstance(data[name], str) or not data[name].strip():
            raise JobError("invalid_job", f"{name} must be a name")
    if data["capability"] not in connector.capabilities:
        raise JobError("unsupported_capability", str(data["capability"]))
    if data["revisit"] not in REVISIT:
        raise JobError("invalid_job", "revisit is once or every_run")

    if not grant.scope or not data["scope"]:
        raise JobError("no_scope")
    try:
        granted, scope = Scope(grant.scope), Scope(data["scope"])
    except BadUrl as exc:
        raise JobError("invalid_job", f"scope: {exc}") from exc
    if not granted.covers(scope):
        raise JobError("scope_exceeds_grant")
    if not isinstance(data["seeds"], list) or not data["seeds"]:
        raise JobError("invalid_job", "seeds must be a list")
    if not all(scope.allows(seed) for seed in data["seeds"]):
        raise JobError("seed_out_of_scope")

    limits = data["limits"]
    if not isinstance(limits, Mapping) or set(limits) - {"requests", "pages", "seconds", "spend"}:
        raise JobError("invalid_job", "limits")
    top = {"requests": _positive(grant.requests, "requests", int), "seconds": _positive(grant.seconds, "seconds")}
    top["pages"] = _positive(grant.pages, "pages", int) if grant.pages is not None else top["requests"]
    merged = {}
    for name in ("requests", "pages", "seconds"):
        wanted = limits.get(name)
        if wanted is None:
            merged[name] = min(top[name], merged["requests"]) if name == "pages" else top[name]
            continue
        _positive(wanted, name, (int, float) if name == "seconds" else int)
        if wanted > top[name]:
            raise JobError("limits_exceed_grant", name)
        merged[name] = wanted
    merged["spend"] = None if limits.get("spend") is None else micros(limits["spend"])

    expected = data["expected"]
    if not isinstance(expected, Mapping) or set(expected) != {"fields", "count", "empty_ok"} \
            or not isinstance(expected["fields"], list) or not all(isinstance(f, str) for f in expected["fields"]) \
            or not isinstance(expected["empty_ok"], bool) \
            or not (expected["count"] is None or (type(expected["count"]) is int and expected["count"] >= 0)):
        raise JobError("invalid_job", "expected")
    if not isinstance(data["options"], Mapping):
        raise JobError("invalid_job", "options")
    body = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    job = Job(data["project"], data["job"], data["capability"], tuple(data["seeds"]), scope, data["revisit"], merged,
              tuple(expected["fields"]), expected["count"], expected["empty_ok"], data["options"],
              hashlib.sha256(body.encode()).hexdigest())
    connector.check_options(job)
    return job
