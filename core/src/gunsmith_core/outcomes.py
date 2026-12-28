"""C2: outcome words. `pending` is a ledger state, not an outcome."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class Outcome(str, Enum):
    OK = "ok"
    ABSENT = "absent"                    # proven, with a source
    NOT_VERIFIABLE = "not_verifiable"    # the evidence is incomplete
    BLOCKED = "blocked"                  # refused; says nothing about what is there
    FAILED = "failed"
    OPTED_OUT = "opted_out"


PENDING = "pending"
DONE = "done"

# A `once` target is finished, and a fresh run skips it, only after one of these.
SETTLED = frozenset({Outcome.OK.value, Outcome.ABSENT.value})


class Signal(str, Enum):
    """What an answer says, before it is turned into an outcome."""
    OK = "ok"                            # from a connector: it looks like content. To the policy: it is what was asked for
    ABSENT = "absent"
    RATE_LIMITED = "rate_limited"
    BLOCKED = "blocked"
    BOT_CHECK = "bot_check"
    SERVER_ERROR = "server_error"        # other 5xx, timeout, transport failure
    CLIENT_ERROR = "client_error"
    REDIRECT = "redirect"                # neutral: neither a success nor a refusal
    UNCLEAR = "unclear"                  # neutral too: an answer that is not what was asked for, or perhaps a check


@dataclass(frozen=True)
class Result:
    outcome: Outcome
    reason: str | None = None
    source: str | None = None            # required for `absent`
    evidence: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.outcome is Outcome.ABSENT and not self.source:
            raise ValueError("an absence needs its source")
