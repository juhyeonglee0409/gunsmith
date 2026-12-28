"""The one place that decides whether an answer is a bot check (section 2.8, decisions 058 and 083).

A check needs evidence that verification took the place of the content: a response header made for it, or a page
that is nothing but a request to verify. A missing field, a short page, a title, a footer, a script, a widget or a
mention in an article is not evidence.

A widget counts only on a page that says nothing else. Beside anything else it changes nothing: the page is read by
the declared job as if the widget were not there. What it guards and which text belongs to it is not asked here.
Whether a value suits its purpose is for the project to judge, or for Susan.

A page that says of itself that it verifies, and hardly anything more, is neither a proven check nor content:
`unclear` says so, and nothing on it is kept.

One thing is asked more strictly. Where a site has refusals, a rest or a check on record, a page that shows a
widget and names nothing else is no proof that the site is well again, in whatever language it speaks.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import cached_property
from html.parser import HTMLParser

from .keys import digest

# Headers that a protection service sends only with a challenge. Enough by themselves.
CHALLENGE_HEADERS = (("cf-mitigated", "challenge"), ("x-vercel-mitigated", "challenge"))

# What a page says that wants a person to do something.
ASKS = re.compile(
    r"(?:verify|confirm|prove|check(?:ing)?|make sure)(?: that)?(?: if)? you(?:['’]?re| are)(?: an?)? (?:human|real person|not an? (?:ro)?bot)"
    r"|are you (?:an? )?(?:human|(?:ro)?bot)|i(?:['’]?m| am) (?:not an? (?:ro)?bot|human)|human verification"
    r"|(?:complete|solve)(?: the| this)? (?:security check|captcha|challenge|puzzle)|press (?:&|and) hold"
    r"|사람인지 확인|로봇이 아닙니다|보안문자", re.I)
# What a page says while it checks by itself.
WAITS = re.compile(
    r"just a moment|(?:checking|verifying)(?: if)?(?: the)?(?: security of)?(?: your| the site)? (?:browser|connection)(?: is secure)?"
    r"|(?:vercel )?security checkpoint|needs to review the security of your connection|verifying you are human"
    r"|잠시만 기다(?:리십시오|려 ?주세요)|연결(?:이)? 안전한지 확인", re.I)
ADDRESS = r"\d+\.\d+\.\d+\.\d+(?::\d+)?"
# What stands around either of them and says nothing about the content.
FILLER = re.compile(
    r"please wait|please|(?:enable|turn on) javascript(?: and cookies)?(?: to continue)?|this process is automatic"
    r"|your browser will redirect(?: to your requested content)?(?: shortly)?|this (?:may|should) take (?:a few|up to \d+|\d+) seconds"
    r"|(?:please )?allow up to \d+ seconds|performance (?:&|and) security by \w+|ddos protection by \w+|(?:cloudflare )?ray id:? ?[0-9a-f]*"
    r"|website owner\? click here to fix|loading|verify|continue|submit|before (?:proceeding|continuing|accessing|you continue)"
    r"|by completing the action below|(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?|" + ADDRESS, re.I)
SPARE_WORDS = 3     # words an instruction may carry beyond the known phrases: "to the site", "in order to"

# Words that the older tools stopped on. Kept as an observation for the operator, never as a reason.
# Sources: Charles detection.py and playwright_phase2.py, Arthur inspect.py.
MENTIONS = re.compile(r"recaptcha|hcaptcha|h-captcha|turnstile|px-captcha|captcha-display|perimeterx|just a moment|checking your browser"
                      r"|security checkpoint|rate limit|too many requests|access denied|attention required", re.I)

HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
UNSEEN = {"script", "style", "template", "svg", "head"}
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
WIDGETS = {"g-recaptcha", "h-captcha", "cf-turnstile", "px-captcha", "captcha-display"}
WIDGET_FRAMES = re.compile(r"google\.com/recaptcha|recaptcha\.net|hcaptcha\.com|challenges\.cloudflare\.com|captcha-delivery\.com", re.I)
ANSWER = re.compile(f"(?:{'|'.join(sorted(WIDGETS))})-response", re.I)     # the field in which a widget leaves its result, also in a fallback without scripts
TEXT_INPUTS = {None, "", "text", "email", "password", "tel", "url", "number", "date", "radio", "file"}
SEARCH = {"q", "s", "query", "search", "keyword", "keywords"}
BLOCKS = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "td", "th", "section", "article", "main", "form", "label", "button", "br",
          "ul", "ol", "dl", "dt", "dd", "table", "blockquote", "pre", "figure", "figcaption", "option", "body", "header", "footer", "nav", "aside", "a", "noscript"}
FRAME = {"nav", "footer", "aside"}      # around the content, never the content

# Marks of one piece of business data. They prove no content. They only keep a page, such as that of a film called
# "Are You Human?", from being doubted for its name, and from being called a check for it as long as no widget is there.
KINDS = r"(?:\w*Product|\w*Article|BlogPosting|Offer|Recipe|Event|JobPosting|Book|Movie|TVSeries|Music\w+|Course|Review|ItemList|Dataset|VideoObject|SoftwareApplication|QAPage|FAQPage)"
DATA_SCRIPT = re.compile(r'"@type"\s*:\s*\[?\s*"' + KINDS + '"')
DATA_TYPE = re.compile(r"schema\.org/" + KINDS + r"(?:\s|$)")
DATA_PAGE = re.compile(r"product|article|book|video\.|music\.", re.I)       # og:type
IN_HEAD = {"base", "basefont", "bgsound", "link", "meta", "title", "noscript", "noframes", "style", "script", "template", "head"}      # anything else ends it, for its end tag may be left out
FEW_LINKS = 5           # help, privacy, terms: what a verification page may link to


@dataclass(frozen=True)
class Check:
    kind: str                           # passive | interactive
    evidence: Mapping[str, object] = field(default_factory=dict)


def _kind_of(text: str) -> str:
    """asks, waits, filler, or content, for one block of text."""
    text = " ".join(text.split())
    says = "asks" if ASKS.search(text) else "waits" if WAITS.search(text) else "filler"
    rest = FILLER.sub(" ", WAITS.sub(" ", ASKS.sub(" ", text)))
    words = re.findall(r"\w+", rest)
    return says if len(words) <= (SPARE_WORDS if says != "filler" else 0) else "content"


def _lasting(text: str) -> list[str]:
    """The words without those that hold a digit, a dot or a slash: request numbers, addresses and times change from
    one answer to the next."""
    return [word for word in text.split() if not re.search(r"[\d/@]|\.\w", word)]


def _is_reference(text: str) -> bool:
    """A line for whoever looks into a request: an address, perhaps a number, and hardly a word beside them."""
    return bool(re.search(ADDRESS, text)) and len(_lasting(text)) <= SPARE_WORDS


def _is_widget(tag: str, attrs: Mapping[str, str | None]) -> bool:
    """A verification widget that a visitor can see."""
    names = set((attrs.get("class") or "").lower().split()) | {(attrs.get("id") or "").lower()}
    return bool(names & WIDGETS or (tag == "iframe" and WIDGET_FRAMES.search(attrs.get("src") or ""))) \
        and (attrs.get("data-size") or "").lower() != "invisible"


def _is_answer(tag: str, attrs: Mapping[str, str | None]) -> bool:
    """The widget's own field, wherever it stands. It is named after the widget."""
    return tag in {"textarea", "input"} and any(ANSWER.search(attrs.get(key) or "") for key in ("name", "id", "class"))


def _is_question(tag: str, attrs: Mapping[str, str | None]) -> bool:
    """A field in which a visitor says something of their own. Not a search, and not the answer of a widget."""
    typed = tag in {"textarea", "select"} or (tag == "input" and (attrs.get("type") or "").lower() in TEXT_INPUTS)
    return typed and (attrs.get("name") or "").lower() not in SEARCH and not _is_answer(tag, attrs)


class _Page(HTMLParser):
    """The visible text of a page, block by block, and the verification widgets in it."""

    def __init__(self, text: str):
        super().__init__()
        self.title, self.blocks = "", [""]
        self.links: set[int] = set()                # which of the blocks are links
        self.headings: set[int] = set()
        self.buttons: set[int] = set()              # labels of buttons
        self.above: set[int] = set()                # texts in a header of the site
        self.beside: set[int] = set()               # texts in an aside
        self.form_of: dict[int, int] = {}           # the form that a block stands in
        self.widgets: list[int | None] = []         # the form each widget of the page's own part stands in
        self.guarded: set[int] = set()              # every form with a widget in it
        self.widget = False                         # is there one anywhere?
        self.asking_forms: set[int | None] = set()  # forms that ask the visitor for something of their own
        self.search_forms: set[int] = set()
        self._in: dict[str, int] = {}
        self._forms: list[int] = []
        self._widget: list[str] = []                # open elements of the widget that the parser is in, itself first
        self._headers: list[bool] = []              # for each open <header>: does it belong to the site?
        self._count = 0
        self.data = False                           # is one piece of business data marked as such?
        self.main = False                           # does the page say which part is its content?
        try:
            self.feed(text.replace("<![", "<! ["))  # html.parser up to 3.12 gives up on an unknown marked section
            self.close()
        except AssertionError:                      # what was read so far has to do
            pass

    def _inside(self, tags) -> bool:
        return any(self._in.get(tag) for tag in tags)

    def _aside(self) -> bool:
        return self._inside(FRAME | UNSEEN) or any(self._headers)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if self._in.get("head") and tag not in IN_HEAD:
            self._in["head"] = 0
        if tag in BLOCKS:
            self.blocks.append("")
        if tag == "header":
            self._headers.append(not self._inside({"main", "article", "section"}))
        self.main = self.main or tag == "main" or attrs.get("role") == "main"
        if tag in UNSEEN | FRAME | HEADINGS | {"title", "main", "article", "section", "a", "button", "noscript"}:
            self._in[tag] = self._in.get(tag, 0) + 1
        if (attrs.get("property") == "og:type" and DATA_PAGE.match(attrs.get("content") or "")) or DATA_TYPE.search(attrs.get("itemtype") or ""):
            self.data = True
        if tag == "form":
            self._count += 1
            self._forms.append(self._count)
        form = self._forms[-1] if self._forms else None     # fields without a form around them belong together too
        own = _is_answer(tag, attrs) or (bool(self._widget) and tag in {"textarea", "select", "input"})
        if (form or not self._aside()) and not own and _is_question(tag, attrs):
            self.asking_forms.add(form)
        if form and tag == "input" and (attrs.get("name") or "").lower() in SEARCH:
            self.search_forms.add(form)
        widget = _is_widget(tag, attrs)
        if tag in self._widget[:1] or (not self._widget and widget and tag not in VOID | {"iframe"}):
            self._widget.append(tag)                # others of its tag, to find its end
        if widget and not self._inside(UNSEEN):
            self.widget = True
            if not self._aside():
                self.widgets.append(form)
            if form:
                self.guarded.add(form)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in BLOCKS:
            self.blocks.append("")
        if self._in.get(tag):
            self._in[tag] -= 1
        if tag in self._widget[:1]:
            self._widget.pop()
        if tag == "form" and self._forms:
            self._forms.pop()
        if tag == "header" and self._headers:
            self._headers.pop()

    def handle_data(self, data):
        if self._in.get("head") and data.strip() and not self._inside({"title", "script", "style", "template", "noscript"}):
            self._in["head"] = 0                    # a text has no place in a head either
        if self._in.get("title"):
            self.title += data
        elif self._in.get("script"):
            self.data = self.data or bool(DATA_SCRIPT.search(data))
        elif not self._inside(UNSEEN | {"nav", "footer"}):
            self.blocks[-1] += data
            number = len(self.blocks) - 1
            if self._in.get("aside"):
                self.beside.add(number)
            elif any(self._headers):
                self.above.add(number)
            if self._in.get("a"):
                self.links.add(number)
            if self._inside(HEADINGS):
                self.headings.add(number)
            if self._forms:
                self.form_of[number] = self._forms[-1]
            if self._in.get("button"):
                self.buttons.add(number)

    @cached_property
    def texts(self) -> list[int]:
        """The blocks of the page's own part that hold a text. If nothing is there at all, the header is the page."""
        said, around = [number for number, block in enumerate(self.blocks) if block.strip()], self.above | self.beside
        own = [number for number in said if number not in around]
        return own or ([] if self.widgets else [number for number in said if number in self.above and number not in self.beside])

    @property
    def blocking(self) -> bool:
        """A visible widget that belongs to no form of the visitor's own."""
        return any(form not in self.asking_forms for form in self.widgets)

    @cached_property
    def titled(self) -> str:
        return _kind_of(self.title) if self.title.strip() else "content"

    @cached_property
    def headed(self) -> set[str]:
        return {_kind_of(self.blocks[number]) for number in self.texts if number in self.headings}

    def screen(self) -> str | None:
        """passive or interactive when the page is nothing but a request to verify."""
        part, titled = self.texts, self.titled
        if titled == "waits" and "asks" in self.headed:         # it says so twice, each time in another way
            return "interactive"
        links = [number for number in part if number in self.links]
        few = set(links) if len(links) <= FEW_LINKS else set()
        sends = [number for number in part if number in self.buttons and self.form_of.get(number) in self.guarded]
        if len(sends) == 1 and len(self.blocks[sends[0]].split()) <= SPARE_WORDS:       # the button of the widget, whatever it says
            few.add(sends[0])
        kinds = {number: _kind_of(self.blocks[number]) for number in part if number not in few}
        if {"asks", "waits"} & set(kinds.values()):     # beside a request the button of a search says nothing
            kinds = {number: kind for number, kind in kinds.items() if number not in self.buttons or self.form_of.get(number) not in self.search_forms - self.guarded}
        kinds = list(kinds.values())
        if "content" in kinds:
            return None
        if "asks" in kinds or (titled == "asks" and kinds):
            return "interactive"
        if self.blocking:                               # nobody asks. It is a screen only if there is nothing else to see
            named = not self.main and any(self.blocks[number].strip() and _kind_of(self.blocks[number]) == "content" for number in self.above | self.beside)     # without a <main> the content may stand there
            return None if named or (links and "waits" not in {titled, *kinds} and titled != "asks") else "interactive"
        # A title alone proves nothing: something on the page has to go with it.
        return "passive" if "waits" in kinds or (titled == "waits" and kinds) else None

    def names(self, lifts: bool = False) -> bool:
        """Is this about something, although it asks to verify? Then a heading names it, and there is more to read.
        The label of a button is nothing to read, nor are a few links. `lifts`: see `unclear`. Then a line that only
        refers to the request is nothing to read either."""
        links = [number for number in self.texts if number in self.links]
        spare = self.buttons.union(links if len(links) <= FEW_LINKS else ())
        said = sum(_kind_of(self.blocks[number]) == "content" for number in self.texts if number not in spare and not (lifts and _is_reference(self.blocks[number])))
        asked = self.headed & {"asks", "waits"}
        return said > 1 and (not self.headed or ("content" in self.headed and not (asked and self.titled in {"asks", "waits"})))


def classify(headers: Mapping[str, str], text: str) -> Check | None:
    """What a selector finds on the page plays no part."""
    sent = {name.lower(): (value or "").strip().lower() for name, value in headers.items()}
    certain = next((name for name, value in CHALLENGE_HEADERS if sent.get(name) == value), None)
    page = _Page(text)
    screen = page.screen()
    if certain:
        return Check(screen or ("interactive" if page.blocking else "passive"), {"signal": f"header {certain}", "mentions": mentions(text)})
    if screen and (page.widgets or not page.data):
        return Check(screen, {"signal": "verification screen", "mentions": mentions(text)})
    return None


def unclear(text: str, lifts: bool = False) -> str | None:
    """Why this page cannot be trusted as content, although it is no proven check either: it asks to verify or to wait
    and says hardly anything else. A widget is no reason, and neither is a value that was read.
    `lifts`: taken for content, the page would end something that the site has on record. Then a widget is a reason,
    wherever it stands, unless the page names something and says more about it."""
    page = _Page(text)
    if lifts and page.widget and not page.names(lifts):
        return "a verification widget, and the page names nothing else"
    if page.data or page.names():
        return None
    asks = lambda numbers: any(_kind_of(page.blocks[number]) in {"asks", "waits"} for number in numbers)
    where = "title" if page.titled in {"asks", "waits"} else "heading" if page.headed & {"asks", "waits"} else "text" if asks(page.texts) else None
    return where and f"the {where} is a request to verify, and the page names nothing else"


def mark(text: str) -> str:
    """A digest of what a page looks like, of its lasting words. No text of the page can be read from it."""
    page = _Page(text)
    words = [w.casefold() for block in (page.title, *(page.blocks[number] for number in page.texts)) for w in _lasting(block)]
    return digest("screen", "", "", " ".join(words), str(len(page.widgets)))


def mentions(text: str) -> list[str]:
    return sorted({m.group(0).lower() for m in MENTIONS.finditer(text)})
