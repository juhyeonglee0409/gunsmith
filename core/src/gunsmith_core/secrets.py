"""C4: read .env files, and keep secret values out of everything that is written."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import quote

from .keys import OTHER_CHARSETS

MIN_SECRET = 4      # a shorter value would match ordinary text
HALF = re.compile("[\ud800-\udfff]")      # half of a character, as a cut emoji leaves it. No file can hold it


def load_env(path: str | Path) -> dict[str, str]:
    """KEY=VALUE lines. Values may be wrapped in single or double quotes. A missing file is empty."""
    values: dict[str, str] = {}
    path = Path(path)
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.removeprefix("export ").strip()] = value
    return values


class Scrubber:
    """Replaces each secret by a placeholder that names its alias, however its characters are encoded.

    The placeholder is safe inside a URL. `restore` puts the value back for a send, so a stored
    reference stays usable without holding the secret, and stays the same when the value changes.
    """

    def __init__(self, secrets: Mapping[str, str] | None = None):
        self._values: dict[str, str] = {}
        for alias, value in (secrets or {}).items():
            if not re.fullmatch(r"[A-Za-z0-9_-]+", alias):
                raise ValueError("a secret alias may hold letters, digits, - and _ only")
            if len(value) < MIN_SECRET:
                raise ValueError(f"secret {alias!r} is too short to be removed safely")
            self._values[alias] = value
        self._kinds: list[tuple[str, str | None]] = []          # for each group of the pattern: alias and charset
        patterns = []
        for alias in sorted(self._values, key=lambda alias: -len(self._values[alias])):       # a longer one may hold a shorter one
            value, seen = self._values[alias], set()
            for charset in (None,) if value.isascii() else (None, *OTHER_CHARSETS):
                form = _any_form(value, charset or "utf-8")
                if form not in seen:
                    seen.add(form)
                    self._kinds.append((alias, charset))
                    patterns.append(f"({form})")
        self._pattern = re.compile("|".join(patterns)) if patterns else None

    @staticmethod
    def placeholder(alias: str, charset: str | None = None) -> str:
        """The charset is part of it only when it is another than UTF-8, so that a request can be put together
        again as the site wrote it."""
        return f"__secret.{alias}.{charset}__" if charset else f"__secret.{alias}__"

    def text(self, value: object) -> str:
        text = HALF.sub("\ufffd", str(value))
        if self._pattern is None:
            return text
        return self._pattern.sub(lambda m: self.placeholder(*self._kinds[m.lastindex - 1]), text)

    def clean(self, value):
        """The same value with every string scrubbed, at any depth, keys included. What JSON does not know
        becomes text, and a number that spells a secret is one."""
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value if self.text(value) == str(value) else self.text(value)
        if isinstance(value, Mapping):
            return {self.text(k): self.clean(v) for k, v in value.items()}
        if isinstance(value, (list, tuple, set, frozenset)):
            return [self.clean(v) for v in value]
        return self.text(value)

    def restore(self, text: str) -> str:
        """Fill the placeholders in. Raises MissingSecret when the caller did not supply one again."""
        def fill(m):
            try:
                return quote(self._values[m.group(1)].encode(m.group(2) or "utf-8", "surrogatepass" if not m.group(2) else "xmlcharrefreplace"), safe="")
            except (KeyError, LookupError, UnicodeError):
                raise MissingSecret(m.group(1)) from None
        return re.sub(r"__secret\.([A-Za-z0-9_-]+?)(?:\.([a-z0-9_-]+?))?__", fill, text)


def redact(text: str, limit: int = 500) -> str:
    """For text that a person typed: drop what usually carries a secret, even one that nobody declared."""
    text = " ".join(text.split())
    text = re.sub(r"(https?://)[^\s/@]*@", r"\1", text)
    text = re.sub(r"(https?://[^\s?#]*)[?#]\S*", r"\1", text)
    text = re.sub(r"(?i)\b(pass(?:word|code)?|pwd|secret|token|api[-_ ]?key|key|cookie|session|authorization|bearer)\b(\s*[=:]\s*|\s+)\S+", r"\1 [removed]", text)
    text = re.sub(r"(?=[\w+/=-]*\d)(?=[\w+/=-]*[A-Za-z])[\w+/=-]{24,}", "[removed]", text)
    return text[:limit].strip()


class MissingSecret(KeyError):
    """A stored reference needs a secret that this run was not given."""


def _any_form(value: str, charset: str = "utf-8") -> str:
    """A pattern for the value in which every character may be plain, percent-encoded once or more often, or
    escaped as in JSON. Encoders disagree about which characters need it, so each one is free. In some charsets
    a byte of a letter is a plain one, and may stand there as such. A letter that the charset does not
    have is written by its number, as `tidy_url` does."""
    out = []
    for char in value:
        data = char.encode(charset, "surrogatepass" if charset == "utf-8" else "xmlcharrefreplace")
        encoded = [f"%(?:25)*{_hex(f'{byte:02X}')}" for byte in data]
        if not char.isascii():
            encoded = [f"(?:{form}|{re.escape(chr(byte))})" if 0x20 < byte < 0x7F else form for byte, form in zip(data, encoded)]
        forms = [re.escape(char), "".join(encoded)]
        if char == " ":
            forms.append(r"\+")
        if char in '"\\/':
            forms.append(re.escape("\\" + char))
        units = char.encode("utf-16-be", "surrogatepass")
        forms.append("".join(r"\\u" + _hex(units[n:n + 2].hex()) for n in range(0, len(units), 2)))
        short = {"\n": "n", "\t": "t", "\r": "r"}.get(char)
        if short:
            forms.append(re.escape("\\" + short))
        out.append("(?:" + "|".join(reversed(forms)) + ")")      # an escaped backslash before a plain one
    return "".join(out)


def _hex(digits: str) -> str:
    return "".join(f"[{d.upper()}{d.lower()}]" if d.isalpha() else d for d in digits)
