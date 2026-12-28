"""C7: identifiers that must not be collected, requested or kept."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

from .keys import BadUrl, Scope, as_read, normalize_url, spellings


class OptOut:
    """An identifier is one of:
    - a URL without a query: matches that address and everything below it
    - a URL with a query: matches that address only
    - any other text (a handle, a host name, an account id): matches a whole host name, a whole path
      segment, a whole query value or a whole field value. Case and a leading @ do not count.
    A part of a word never matches. In an address a name counts in every charset that pages are written in.
    """

    def __init__(self, identifiers: Iterable[str] = ()):
        self.words: set[str] = set()
        self.exact: set[str] = set()
        self.scopes: list[Scope] = []
        for identifier in (form for given in identifiers for form in as_read(str(given))):
            identifier = identifier.strip()
            if not identifier:
                continue
            try:
                url = normalize_url(identifier)
            except BadUrl:
                self.words.add(_word(identifier))
            else:
                if "?" in url:
                    self.exact.add(url)
                else:
                    self.scopes.append(Scope([url]))

    @classmethod
    def load(cls, path: str | Path | None) -> "OptOut":
        """A JSON list, or an object whose values are lists or objects keyed by identifier
        (such as {"handles": {...}}). A missing file is empty; an unreadable one is an error."""
        if path is None or not Path(path).exists():
            return cls()
        return cls(_identifiers(json.loads(Path(path).read_text(encoding="utf-8"))))

    def __bool__(self) -> bool:
        return bool(self.words or self.scopes or self.exact)

    def matches(self, *values: object) -> bool:
        return bool(self) and any(self._one(v) for v in _strings(values))

    def _one(self, text: str) -> bool:
        return any(self._spelled(spelling) for spelling in spellings(text))

    def _spelled(self, text: str) -> bool:
        if any(scope.allows(text) for scope in self.scopes):
            return True
        if self.exact:
            try:
                if normalize_url(text) in self.exact:
                    return True
            except BadUrl:
                pass
        return not self.words.isdisjoint(_words(text))


def _identifiers(data) -> list[str]:
    if isinstance(data, list):
        return [str(x) for x in data]
    if isinstance(data, Mapping):
        out: list[str] = []
        for value in data.values():
            if isinstance(value, (list, Mapping)):
                out += [str(x) for x in value]
        return out
    raise ValueError("an opt-out file holds a JSON list or object")


def _word(text: str) -> str:
    return unquote(text).strip().lstrip("@").rstrip(".").casefold()


def _words(text: str) -> set[str]:
    words = {_word(text)}
    try:
        normalize_url(text)
        parts = urlsplit(text)
    except (BadUrl, ValueError):
        return words
    words.add(_word(parts.hostname or ""))
    words |= {_word(s) for s in parts.path.split("/") if s}
    words |= {_word(v) for _, v in parse_qsl(parts.query)}
    return words


def _strings(value) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif value is None or isinstance(value, bool):
        return
    elif isinstance(value, Mapping):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for v in value:
            yield from _strings(v)
    else:                                       # an account id is an account id, also when it comes as a number
        yield str(value)
        if isinstance(value, float) and value.is_integer():
            yield str(int(value))
