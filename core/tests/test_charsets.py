"""B03 of the second joint review: opt-outs and secrets in addresses that are not written in UTF-8."""

import json
import os

from isolate import timing_lock
from urllib.parse import quote

from harness import check, equal, main, test
from bench import Bench, on_disk, web_job
from fake_sites import Reply, Sites, detail
from fixture_connectors import FixtureWeb
from gunsmith_core.deletion import forget
from gunsmith_core.keys import OTHER_CHARSETS, _for_query as charset_of
from gunsmith_core.optout import OptOut
from gunsmith_core.secrets import Scrubber

NAME = "구름빛"
ok = lambda n, path: Reply(body=detail("T"))
enc = lambda text, charset: quote(text.encode(charset), safe="")
browser = lambda text, charset: "".join(chr(b) if chr(b).isalnum() and b < 128 else f"%{b:02X}" for b in text.encode(charset))


def site(links, charset="euc-kr"):
    page = f'<html><head><meta charset="{charset}"></head><body><main id="list">' + "".join(f'<article><a href="{x}">x</a></article>' for x in links) + "</main></body></html>"
    return lambda n, p: Reply(raw=page.encode(charset), headers={"Content-Type": f"text/html; charset={charset}"}) if p == "/list" else Reply(body=detail("T"))


def run(b, s, secrets=None, **more):
    from bench import default_connector
    c = default_connector()
    if secrets:
        c.secrets = secrets
    return b.run(web_job(s.url["shop"] + "/list", detail_links="article a[href]"), c, **more)


@test("B03 #15 an opted-out name on a page in another charset is not asked for")
def _(tmp):
    links = {"written in letters": f"/u?name={NAME}", "encoded by the page": f"/u?name={enc(NAME, 'cp949')}", "in lower case": f"/u?name={enc(NAME, 'cp949').lower()}", "in the path": f"/u/{enc(NAME, 'cp949')}/a", "in the path, in letters": f"/u/{NAME}", "in UTF-8": f"/u?name={enc(NAME, 'utf-8')}"}
    for number, (name, link) in enumerate(links.items()):
        with Sites(shop=site([link, "/u?name=%B3%EB%B6%F5%BA%B0", "/ok"])) as s:
            b = Bench(tmp, f"p{number}", f"s{number}")
            r = run(b, s, optout=OptOut([NAME]))
            equal(name, (sorted(s.paths("shop")), r.outcomes), (["/list", "/ok", "/u?name=%B3%EB%B6%F5%BA%B0"], {"ok": 3, "opted_out": 1}))
        with Sites(shop=site([link, "/ok"])) as s:
            b = Bench(tmp, f"q{number}", f"t{number}")
            run(b, s)
            fetched = [p for p in s.paths("shop") if p.startswith("/u")]
            counts = forget(NAME, b.storage, b.state)
            seen = on_disk(tmp / f"q{number}", tmp / f"t{number}")
            equal("  and forget finds it", (len(fetched), counts["targets"], counts["items"], [f for f in (fetched[0], enc(NAME, "cp949"), enc(NAME, "utf-8"), NAME) if f in seen]), (1, 1, 1, []))


@test("B03 #15 every kind of identifier, in every charset that a page may use")
def _(tmp):
    for charset, name in {"cp949": "똠상자빛", "euc_jp": "四角星空", "cp932": "パーツ表", "gb18030": "绿叶", "big5": "藍方塊", "cp1252": "Boxé", "cp1251": "Снег", "utf-8": "구름빛"}.items():
        who = OptOut([name])
        for form in (enc(name, charset), browser(name, charset)):
            equal(f"{charset}, {form}", (who.matches(f"http://x.example/s?q={form}"), who.matches(f"http://x.example/p/{form}/z"), who.matches({"from": f"q={form}", "id": form})), (True, True, True))
        equal("  part of a word is none", who.matches(f"http://x.example/s?q=a{enc(name, charset)}"), False)
    page, below = OptOut([f"http://x.example/s?q={NAME}"]), OptOut([f"http://x.example/{NAME}"])
    equal("an address with a query", (page.matches(f"http://x.example/s?q={enc(NAME, 'cp949')}"), page.matches("http://x.example/s?q=%C0%CC"), page.matches(f"http://x.example/s?q={enc(NAME, 'cp949')}&p=2")), (True, False, False))
    equal("an address and what is below it", (below.matches(f"http://x.example/{enc(NAME, 'cp949')}/a?b=1"), below.matches("http://x.example/%C0%CC")), (True, False))
    equal("plain text is what it was", (OptOut(["bea"]).matches("http://x.example/bea?x=100%"), OptOut(["bea"]).matches("50% off"), OptOut(["50%"]).matches("50%")), (True, False, True))


@test("B03 #16 a secret in letters, on a page in another charset")
def _(tmp):
    secret = "모의표식-똠7"
    for number, (name, link) in enumerate({"written in letters": f"/u?k={secret}&n=1", "encoded by the page": f"/u?k={browser(secret, 'cp949')}&n=1", "in UTF-8": f"/u?k={enc(secret, 'utf-8')}&n=1"}.items()):
        with Sites(shop=site([link], "cp949" if number < 2 else "utf-8")) as s:
            b = Bench(tmp, f"p{number}", f"s{number}")
            r = run(b, s, {"site": secret})
            wanted = enc(secret, "cp949" if number < 2 else "utf-8")
            seen = on_disk(tmp / f"p{number}", tmp / f"s{number}")
            equal(f"{name}: the site gets its own spelling", (r.outcomes, [p.upper() for p in s.paths("shop") if p != "/list"]), ({"ok": 2}, [f"/u?k={wanted}&n=1".upper()]))
            equal("  and nothing of it is on the disk", [f for f in (secret, wanted, browser(secret, "cp949"), wanted.lower(), json.dumps(secret)[1:-1]) if f in seen], [])
    scrub = Scrubber({"site": secret, "plain": "abc+12"})
    for charset in ("cp949", "utf-8"):
        text = f"http://x.example/?k={enc(secret, charset)}"
        kept = scrub.text(text)
        equal(f"{charset}: put back as it was", (secret[0] in kept, "secret.site" in kept, scrub.restore(kept)), (False, True, text))
    two = f"http://x.example/?k={enc(secret, 'cp949')}{enc(secret, 'cp949')}&b={enc(secret, 'cp949')}__"
    equal("several in a row", scrub.restore(scrub.text(two)), two)
    equal("a secret without such letters has one placeholder", scrub.text("abc%2B12"), "__secret.plain__")


@test("B02 #25 a page that says EUC-KR and uses the letters that Windows added to it")
def _(tmp):
    from bench import default_connector
    page = '<html><head><meta charset="euc-kr"></head><body><h1>{}</h1><main id="list"><article><a href="/s?q=똠">x</a></article></main></body></html>'
    with Sites(shop=lambda n, p: Reply(raw=page.format("똠상자빛 펲별조각").encode("cp949"), headers={"Content-Type": "text/html"})) as s:
        b = Bench(tmp)
        b.run(web_job(s.url["shop"] + "/a"), default_connector())
        equal("read", b.titles(), ["똠상자빛 펲별조각"])
        b.run(web_job(s.url["shop"] + "/list", detail_links="article a[href]"), default_connector())
        equal("and written into an address", s.paths("shop")[2:], ["/s?q=%8Cc"])


# ---------------------------------------------------------------- the whole set

NAMES = ("구름빛", "四角星空", "绿叶", "藍方塊", "Снег", "Łukzyk", "Şüxto", "Μπλέξ", "ירק", "جبلث", "แตงโม", "Krāsx", "Ștafz", "Đặngx", "Þúx", "Boxé", "Ħamrx")
OTHERS = ("노란별", "青色小箱", "蓝框", "木方格", "Точка", "Paxtł", "Köxçe", "Χρέξδ", "ירח", "زهرزة", "กรอบข", "Xlzė", "Zoniță", "Xạnh", "Ísfbox", "Xyë", "Ġarġ")


def held(charset):
    """A name that this charset can write, and somebody else in the same letters."""
    for name, other in zip(NAMES, OTHERS):
        try:
            name.encode(charset), other.encode(charset)
            return name, other
        except UnicodeEncodeError:
            continue
    raise AssertionError(f"no name for {charset}")


@test("B03 #15 #16 in every charset in which the core can write a query, it also reads names and secrets")
def _(tmp):
    import encodings.aliases
    known = sorted(set(encodings.aliases.aliases) | set(encodings.aliases.aliases.values()))
    writes = {charset_of(name) for name in known} - {"utf-8"}
    equal("every codec of Python that a page may name is written as one of these, or as UTF-8", writes - set(OTHER_CHARSETS), set())
    check(f"{len(OTHER_CHARSETS)} charsets, the ones of the web among them", len(set(OTHER_CHARSETS)) >= 30 and {"koi8-r", "iso8859-2", "cp1250", "cp1253", "cp1254", "cp1255", "cp1256", "cp874"} <= set(OTHER_CHARSETS), OTHER_CHARSETS)
    for number, charset in enumerate(OTHER_CHARSETS):
        name, other = held(charset)
        raw = f"/u?name={name}", f"/v?name={enc(name, charset)}", f"/w?name={other}", f"/x?name={enc(other, charset)}"
        with Sites(shop=site(raw, charset)) as s:
            b = Bench(tmp, f"p{number}", f"s{number}")
            r = run(b, s, optout=OptOut([name]))
            asked = sorted(p[:2] for p in s.paths("shop"))
            b = Bench(tmp, f"q{number}", f"t{number}")
            run(b, s)
            counts = forget(name, b.storage, b.state)
            seen = on_disk(tmp / f"q{number}", tmp / f"t{number}")
            left = [f for f in (name, enc(name, charset), enc(name, "utf-8")) if f in seen]
        secret = f"{name}-{other}9"
        with Sites(shop=site([f"/u?k={secret}", f"/v?k={enc(secret, charset)}"], charset)) as s:
            run(Bench(tmp, f"r{number}", f"v{number}"), s, {"site": secret})
            sent = {p[5:].upper() for p in s.paths("shop") if p != "/list"}
            seen = on_disk(tmp / f"r{number}", tmp / f"v{number}")
        equal(f"{charset}: {name}", (asked, r.outcomes, counts["targets"], left, sent, [f for f in (secret, enc(secret, charset), enc(name, charset)) if f in seen]),
              (["/l", "/w", "/x"], {"ok": 3, "opted_out": 2}, 2, [], {enc(secret, charset).upper()}, []))


@test("B03 #15 #16 whatever the core writes for a name, on a page in any charset, it also reads, hides and puts back")
def _(tmp):
    import encodings.aliases
    from gunsmith_core.keys import tidy_url
    pages = {charset_of(name): name for name in sorted(set(encodings.aliases.aliases) | set(encodings.aliases.aliases.values()) | {"no-such-thing"})}
    names = [*NAMES, *OTHERS, "구름빛é", "Łukzyk김", "별😀조각", "a€b£c", "ゆき〜", "a¢£¬‖−〜¥‾b"]
    asked = [(name, charset, tidy_url(f"http://x.example/u?name={name}&n=1", pages[charset])) for name in names for charset in pages]
    equal(f"{len(names)} names in {len(pages)} charsets, all of them are written", (len(asked), all(url.isascii() for _, _, url in asked)), (len(names) * len(pages), True))
    who = {name: OptOut([name]) for name in names}
    equal("read", [(name, charset) for name, charset, url in asked if not who[name].matches(url)], [])
    equal("and in the path of an address", [(n, c) for n, c, url in asked if not who[n].matches("http://x.example/" + url.split("=")[1].split("&")[0] + "/a")], [])
    equal("read as nobody else", [(name, other) for name, charset, url in asked for other in names if other != name and who[other].matches(url)], [])
    scrub = {name: Scrubber({"site": name}) for name in names if len(name) >= 4}
    hidden = [(name, charset, url, scrub[name].text(url)) for name, charset, url in asked if name in scrub]
    equal("hidden", [(name, charset) for name, charset, url, text in hidden if "secret.site" not in text or url[26:30] in text], [])
    equal("put back as it was", [(name, charset) for name, charset, url, text in hidden if scrub[name].restore(text) != url], [])


@test("B03 #15 #16 a letter that the charset of the page does not have")
def _(tmp):
    equal("a number that is no letter is none", [OptOut([NAME]).matches(f"http://x.example/?q=%26%23{n}%3B") for n in (55296, 1114112, 9999999)], [False] * 3)
    for number, link in enumerate(("/u?name=Box&#233;", "/u?name=Box%26%23233%3B", "/u?name=Box%26%23233%3b")):
        page = f'<html><head><meta charset="euc-kr"></head><body><main id="list"><article><a href="{link}">x</a></article><article><a href="/ok">x</a></article></main></body></html>'.encode("ascii")
        serve = lambda n, p: Reply(raw=page, headers={"Content-Type": "text/html; charset=euc-kr"}) if p == "/list" else ok(n, p)
        with Sites(shop=serve) as s:
            b = Bench(tmp, f"p{number}", f"s{number}")
            r = run(b, s, optout=OptOut(["Boxé"]))
            equal(f"{link}: opted out", (sorted(s.paths("shop")), r.outcomes), (["/list", "/ok"], {"ok": 2, "opted_out": 1}))
            s.clear()
            b = Bench(tmp, f"q{number}", f"t{number}")
            run(b, s)
            sent = next(p for p in s.paths("shop") if p.startswith("/u"))
            counts = forget("Boxé", b.storage, b.state)
            equal("  asked for as before, and forget finds it", (sent.upper(), counts["targets"], "%26%23233%3b" in on_disk(tmp / f"q{number}").lower()), ("/U?NAME=BOX%26%23233%3B", 1, False))
            s.clear()
            r = run(Bench(tmp, f"r{number}", f"v{number}"), s, {"site": "Boxé"})
            seen = on_disk(tmp / f"r{number}", tmp / f"v{number}")
            equal("  as a secret", (next(p for p in s.paths("shop") if p.startswith("/u")).upper(), r.outcomes, [f for f in ("Boxé", "%26%23233", "&#233;") if f in seen]), ("/U?NAME=BOX%26%23233%3B", {"ok": 3}, []))


# ---------------------------------------------------------------- redirects

@test("B05 #9 a redirect to a site whose name is not in Latin letters")
def _(tmp):
    from bench import default_connector
    from gunsmith_core.job import Grant
    from gunsmith_core.keys import Scope
    from gunsmith_core.runner import _join
    raw = lambda text, charset="utf-8": text.encode(charset).decode("latin-1")
    inside = Scope(["http://한글.example/", "http://shop.example/"])
    places = {"http://한글.example/x": True, "//한글.example/x?q=한글": True, "http:\\\\한글.example\\x": True, "HTTP://한글.example": True, "http://xn--bj0bj06e.example/x": True, "/한글": True, "http://남의집.example/x": False, "http://한글.example.evil.example/": False, "http://shop.example@한글.evil.example/": False, "http://shop.example%2F한글.evil.example/": False, "http://shop.example%2F@evil.example/": False}
    for place, allowed in places.items():
        equal(place, inside.allows(_join("http://shop.example/old", raw(place)) or ""), allowed)
    equal("in the older charset of its site it cannot be read", inside.allows(_join("http://shop.example/old", raw("http://한글.example/x", "euc-kr")) or ""), False)
    equal("the rest of the address keeps its bytes", _join("http://shop.example/", raw("http://한글.example/") + raw("김?q=김", "euc-kr")), "http://한글.example/%B1%E8?q=%B1%E8")
    with Sites(shop=lambda n, p: Reply(302, headers={"Location": raw(f"http://한글.localhost:{s.url['shop'].rsplit(':', 1)[1]}/new")}) if p == "/old" else ok(n, p)) as s:
        there = f"http://한글.localhost:{s.url['shop'].rsplit(':', 1)[1]}/"

        class Resolves(FixtureWeb):                     # curl knows that `localhost` is here, Python may not
            def fetch(self, target, url, timeout):
                return super().fetch(target, url.replace("xn--bj0bj06e.localhost", "127.0.0.1"), timeout)
        for number, scope in enumerate(([s.url["shop"] + "/", there], [s.url["shop"] + "/"])):
            s.clear()
            c = default_connector()
            r = Bench(tmp, f"h{number}", f"hs{number}").run(web_job(s.url["shop"] + "/old", scope), c if type(c) is not FixtureWeb else Resolves(), Grant(tuple(scope)))
            equal("followed when it is in the scope" if not number else "and refused when it is not", (s.paths("shop"), r.outcomes), (["/old", "/new"], {"ok": 1}) if not number else (["/old"], {"not_verifiable": 1}))



@test("B04 #9 #15 #21 a redirect is asked for in the bytes of its header")
def _(tmp):
    from bench import default_connector
    places = {"EUC-KR": "/u?name=네모빛".encode("cp949"), "UTF-8": "/u?name=네모빛".encode(), "UTF-8, letters that Latin-1 has too": "/u?name=Boxé".encode(), "Latin-1": "/u?name=Boxé".encode("latin-1"), "EUC-KR in the path": "/네모빛/a".encode("cp949"),
              "encoded already": b"/u?name=%B1%E8", "with a space": "/a b?c=김".encode("cp949")}
    for number, (name, place) in enumerate(places.items()):
        there = "".join(chr(b) if 0x20 < b < 0x7F else f"%{b:02X}" for b in place)
        with Sites(shop=lambda n, p: Reply(302, headers={"Location": place.decode("latin-1")}) if p == "/old" else ok(n, p) if p == there else Reply(404)) as s:
            b = Bench(tmp, f"p{number}", f"s{number}")
            r = b.run(web_job(s.url["shop"] + "/old"), default_connector())
            equal(name, (s.paths("shop"), r.outcomes), (["/old", there], {"ok": 1}))
    with Sites(shop=lambda n, p: Reply(302, headers={"Location": f"/u?name={NAME}".encode("cp949").decode("latin-1")}) if p == "/old" else ok(n, p)) as s:
        b = Bench(tmp, "o", "os")
        r = b.run(web_job(s.url["shop"] + "/old"), default_connector(), optout=OptOut([NAME]))
        equal("to somebody who opted out", (s.paths("shop"), r.outcomes), (["/old"], {"opted_out": 1}))


@test("B02 B03 #7 a long list on a page in another charset is read in one go")
def _(tmp):
    import time

    def work(count):
        links = [f"/i/{i}?q=가나다" for i in range(count)]
        body = ("<html><head><meta charset='euc-kr'></head><body><main id='list'>" + "".join(f"<article><a href='{x}'>{'글 ' * 100}</a></article>" for x in links) + "</main></body></html>").encode("euc-kr")
        with Sites(shop=lambda n, p: Reply(raw=body, headers={"Content-Type": "text/html; charset=euc-kr"})) as s:
            began = time.process_time()
            r = Bench(tmp, f"p{count}", f"s{count}").run(web_job(s.url["shop"] + "/list", detail_links="article a[href]", limits={"requests": 1}), optout=OptOut(["nobody", NAME]))
            took = time.process_time() - began
        equal(f"one page, {count:,} links", (r.outcomes["ok"], r.pending), (1, count))
        return took
    with timing_lock(os.environ.get("CORE_CHARSET_LOCK")):
        small, large = work(1000), work(4000)
    # Four times as much for four times the links. If each link read the page again, it would be about sixteen times.
    check(f"the work grows with the list and not with its square: {small:.2f}, {large:.2f}", large < 6 * small, large / small)


main()
