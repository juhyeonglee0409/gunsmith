"""C6: the optional robots.txt check. Three answers: allowed, disallowed, unknown.

The parser comes from the connector, because the standard library's own one answers differently
between Python versions. Off by default (decision 055); then no lookup is made and no permission is
implied.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from .keys import origin

DIRECTIVE = re.compile(r"^\s*(user-agent|allow|disallow|crawl-delay|request-rate|sitemap)\s*:", re.I | re.M)


@dataclass(frozen=True)
class Rules:
    """What the parser found for the literal group `*`."""
    allows: Callable[[str], bool]
    interval: float | None = None       # the longer of Crawl-delay and seconds per request


ALLOW_ALL = Rules(lambda url: True)


class RobotsGate:
    """One lookup per origin and run. `needed` -> `loading` -> `settled` or, when refused, back to `needed`."""

    def __init__(self, enabled: bool = False, parser: Callable[[str], Rules] | None = None):
        if enabled and parser is None:
            raise ValueError("a robots check needs the connector's parser")
        self.enabled, self.parser = enabled, parser
        self._state: dict[str, str] = {}
        self._rules: dict[str, Rules] = {}
        self._denied: dict[str, str] = {}       # origin -> robots_unreachable | robots_unknown

    def state(self, url: str) -> str:
        return self._state.get(origin(url), "needed")

    def loading(self, url: str) -> None:
        self._state[origin(url)] = "loading"

    def unsettled(self, url: str) -> None:
        """Refused or never sent. The next eligible request for this origin is the lookup again."""
        self._state[origin(url)] = "needed"

    def settle(self, url: str, rules: Rules) -> None:
        self._state[origin(url)], self._rules[origin(url)] = "settled", rules

    def deny(self, url: str, reason: str) -> None:
        self._state[origin(url)], self._denied[origin(url)] = "settled", reason

    def refusal(self, url: str, sent: str) -> str | None:
        """Why this page may not be requested, once the lookup is settled. None: it may. `sent` is the address as it
        goes out, with its secrets: the rules are about that one."""
        where = origin(url)
        if where in self._denied:
            return self._denied[where]
        return None if self._rules[where].allows(sent) else "robots_disallowed"

    @staticmethod
    def lookup_url(url: str) -> str:
        return origin(url) + "/robots.txt"
