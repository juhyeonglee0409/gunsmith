"""Identities shared by every engine and project: normalized URLs, digests, limit groups and scope."""

from __future__ import annotations

import codecs
import hashlib
import json
import re
from dataclasses import dataclass
from urllib.parse import SplitResult, parse_qsl, quote, unquote_to_bytes, urlencode, urlsplit, urlunsplit

KEY_VERSION = 1
DEFAULT_PORTS = {"http": 80, "https": 443}
TRACKING = {"gclid", "fbclid"}
_UNRESERVED = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")


# What pages and addresses are written in besides UTF-8: the older charsets of the web. An address does not say in
# which. The core writes a query in one of these or in UTF-8, and looks for names and secrets in all of them. Both
# go by this one list, so that nothing can be written that is not read. A page in any other charset gets UTF-8.
OTHER_CHARSETS = ("cp949", "cp932", "euc_jp", "gb18030", "big5", "big5hkscs", "cp1252", "cp1250", "cp1251", "cp1253", "cp1254", "cp1255", "cp1256",
                  "cp1257", "cp1258", "cp874", "tis-620", "cp866", "koi8-r", "koi8-u", "iso8859-2", "iso8859-3", "iso8859-4", "iso8859-5", "iso8859-6",
                  "iso8859-7", "iso8859-8", "iso8859-9", "iso8859-10", "iso8859-11", "iso8859-13", "iso8859-14", "iso8859-15", "iso8859-16", "mac-roman", "mac-cyrillic")
# A page that names the older set is read in the larger one, as browsers do.
READ_AS = {"euc_kr": "cp949", "shift_jis": "cp932", "gb2312": "gb18030", "gbk": "gb18030", "iso8859-1": "cp1252", "ascii": "cp1252"}


def digest(kind: str, project: str, job: str, *identity: str) -> str:
    """SHA-256 of a compact JSON array. Never put a run ID, an engine or a secret into `identity`."""
    body = json.dumps([KEY_VERSION, kind, project, job, *identity], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8", "surrogatepass")).hexdigest()


class BadUrl(ValueError):
    pass


def tidy_url(url: str, charset: str = "utf-8") -> str:
    """An address as a page or a redirect writes it, in the form that a browser would ask for. Spaces and
    letters are encoded, a query in the charset of its page. What is no web address stays as it is. The
    addresses of a job and of its scope do not go through here: those have to be written correctly."""
    if not isinstance(url, str):
        return url
    url = re.sub(r"[\t\n\r]", "", url.strip("".join(map(chr, range(0x21)))))
    scheme = re.match(r"([A-Za-z][A-Za-z0-9+.-]*):", url)
    if scheme and scheme.group(1).lower() not in DEFAULT_PORTS:
        return url
    head, mark, query = url.partition("#")[0].partition("?")        # a fragment is never sent
    charset = _for_query(charset)
    head = re.sub(r"[\x00-\x20\x7f]", lambda m: f"%{ord(m.group(0)):02X}", head.replace("\\", "/"))
    query = re.sub(r"[^\x21-\x7e]|\\", lambda m: quote(m.group(0).encode(charset, "xmlcharrefreplace"), safe=""), query)
    return head + mark + query


def _for_query(charset: str) -> str:
    """The charset of a page as it is used for a query: one that is on the list, or else UTF-8, as for Unicode."""
    try:
        name = codecs.lookup(charset).name
    except LookupError:
        return "utf-8"
    name = READ_AS.get(name, name)
    return name if name in OTHER_CHARSETS else "utf-8"


def _by_number(text: str) -> str:
    """`&#233;` as the letter that it stands for. `tidy_url` writes a letter so when the charset does not have it."""
    def letter(m):
        number = int(m.group(1))
        return chr(number) if number < 0x110000 and not 0xD800 <= number < 0xE000 else m.group(0)
    return re.sub(r"&#([0-9]{1,7});", letter, text)


def as_read(text: str) -> list[str]:
    """The text, and what it is after a page in an older charset wrote it and somebody read it. They are the same
    but for a few signs: a `〜` that is written in Shift_JIS is read as `～`."""
    return list(dict.fromkeys([text, *(_by_number(text.encode(c, "xmlcharrefreplace").decode(c, "replace")) for c in OTHER_CHARSETS)]))


def spellings(text: str) -> list[str]:
    """The same text with its percent-encoded letters read in every charset that fits, and written in UTF-8.
    Whoever looks for a name in an address has to look in all of them. The first one is the text itself."""
    if not re.search(r"%[89A-Fa-f][0-9A-Fa-f]|%26%23[0-9]", text):
        return [text]
    parts, found = re.split(r"([/?&=#+;:])", text), [text]
    for charset in OTHER_CHARSETS:
        out = []
        for part in parts:
            try:
                out.append(quote(_by_number(unquote_to_bytes(part).decode(charset)), safe="") if "%" in part else part)
            except UnicodeDecodeError:                  # this part is not in this charset
                out.append(part)
        found.append("".join(out))
    return list(dict.fromkeys(found))


def _split(url: str) -> tuple[SplitResult, str, int]:
    """(parts, host, effective port). Refuses what two parsers could read differently."""
    if not isinstance(url, str) or re.search(r"[\x00-\x20\x7f\\]", url):
        raise BadUrl("whitespace, control character or backslash in the URL")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise BadUrl("the URL cannot be parsed") from exc
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").rstrip(".")
    if scheme not in DEFAULT_PORTS or not host:
        raise BadUrl("only absolute http and https URLs are used")
    if parts.username is not None or parts.password is not None:
        raise BadUrl("credentials in the URL")
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise BadUrl("the host name cannot be encoded") from exc
    return parts._replace(scheme=scheme), host, port or DEFAULT_PORTS[scheme]


def _path(path: str) -> str:
    """Decode what needs no encoding (so %2e%2e is seen as ..), encode the rest, resolve dot segments."""
    path = path.encode("utf-8").decode("latin-1")
    path = re.sub(r"[^\x21-\x7e]", lambda m: f"%{ord(m.group(0)):02X}", path)

    def one(m):
        char = chr(int(m.group(1), 16))
        return char if char in _UNRESERVED else f"%{m.group(1).upper()}"
    path = re.sub(r"%([0-9A-Fa-f]{2})", one, path)
    out: list[str] = []
    segments = path.split("/")
    for segment in segments:
        if segment == "..":
            if len(out) > 1:
                out.pop()
        elif segment != ".":
            out.append(segment)
    if segments[-1] in {".", ".."}:
        out.append("")
    result = "/".join(out)
    return result if result.startswith("/") else "/" + result


def _netloc(scheme: str, host: str, port: int) -> str:
    host = f"[{host}]" if ":" in host else host
    return host if port == DEFAULT_PORTS[scheme] else f"{host}:{port}"


def request_url(url: str) -> str:
    """The URL as it is sent: same query, no fragment. Letters that no request line can hold are encoded."""
    parts, host, port = _split(url)
    query = re.sub(r"[^\x21-\x7e]", lambda m: "".join(f"%{byte:02X}" for byte in m.group(0).encode("utf-8", "replace")), parts.query)
    return urlunsplit((parts.scheme, _netloc(parts.scheme, host, port), _path(parts.path), query, ""))


def normalize_url(url: str) -> str:
    """The URL as an identity: also with a sorted query and without tracking parameters. Bytes that are no
    UTF-8, as in an EUC-KR address, go through as they are: two values must not become one."""
    parts, host, port = _split(url)
    query = sorted((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True, errors="surrogateescape")
                   if k.lower() not in TRACKING and not k.lower().startswith("utm_"))
    return urlunsplit((parts.scheme, _netloc(parts.scheme, host, port), _path(parts.path), urlencode(query, encoding="utf-8", errors="surrogateescape"), ""))


def origin(url: str) -> str:
    parts, host, port = _split(url)
    return f"{parts.scheme}://{_netloc(parts.scheme, host, port)}"


# ---------------------------------------------------------------- limit groups

@dataclass(frozen=True)
class LimitGroup:
    """The budget a target draws on. `id` is the same for every project and engine that shares it."""
    id: str
    label: str      # shown to the operator; never holds a path, a query or an account


def site_group(url: str) -> LimitGroup:
    parts, host, port = _split(url)
    site = _netloc(parts.scheme, host, port)
    return LimitGroup(f"site:{site}", site)


def credential_group(provider: str, alias: str) -> LimitGroup:
    """`alias` is a stable name the operator gives the credential, never the credential."""
    if not provider or not alias:
        raise ValueError("a credential group needs a provider and an alias")
    return LimitGroup("credential:" + digest("group", "", "", provider, alias), provider)


# ---------------------------------------------------------------- scope

class Scope:
    """Allowed sites and paths, compared as scheme, host, effective port and whole path segments."""

    def __init__(self, entries):
        self.entries = tuple(entries)
        self._parsed = [self._parse(e, entry=True) for e in self.entries]

    @staticmethod
    def _parse(url: str, entry: bool = False):
        parts, host, port = _split(url)
        if entry and (parts.query or parts.fragment):
            raise BadUrl("a scope entry has no query or fragment")
        segments = [s for s in _path(parts.path).split("/") if s]
        return parts.scheme, host, port, segments

    def allows(self, url: str) -> bool:
        try:
            scheme, host, port, segments = self._parse(url)
        except BadUrl:
            return False
        return any((scheme, host, port) == (s, h, p) and segments[:len(prefix)] == prefix
                   for s, h, p, prefix in self._parsed)

    def covers(self, other: "Scope") -> bool:
        return all(self.allows(entry) for entry in other.entries)
