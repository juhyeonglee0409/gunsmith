"""C2 outcomes, C4 secrets, C5 files, C7 opt-outs, and the identities they share."""

import json
import subprocess
from urllib.parse import quote, quote_plus

from harness import command, check, equal, main, raises, test

from gunsmith_core import keys, outcomes
from gunsmith_core.files import Lock, atomic_write
from gunsmith_core.keys import BadUrl, Scope, credential_group, digest, normalize_url, request_url, site_group
from gunsmith_core.optout import OptOut
from gunsmith_core.secrets import MissingSecret, Scrubber, load_env


@test("C2: six outcomes, and an absence needs a source")
def _(tmp):
    equal("outcomes", sorted(o.value for o in outcomes.Outcome),
          ["absent", "blocked", "failed", "not_verifiable", "ok", "opted_out"])
    check("pending is not an outcome", outcomes.PENDING not in {o.value for o in outcomes.Outcome})
    raises("absent without a source is refused", ValueError, lambda: outcomes.Result(outcomes.Outcome.ABSENT))


@test("C4: load_env")
def _(tmp):
    equal("a missing file", load_env(tmp / "none"), {})
    (tmp / ".env").write_text("# note\nA=1\n\nB = 'two words'\nexport C=\"x=y\"\nbroken\n", encoding="utf-8")
    equal("values", load_env(tmp / ".env"), {"A": "1", "B": "two words", "C": "x=y"})


@test("#16 C4: a secret is removed in plain, URL-encoded and JSON form")
def _(tmp):
    secret = 'p@ss/w+rd é"1'
    s = Scrubber({"site": secret})
    forms = {"plain": secret, "quote": quote(secret, safe=""), "quote, slash kept": quote(secret), "plus": quote_plus(secret),
             "lower-case hex": quote(secret, safe="").lower().replace("p%40ss", "p%40ss"), "twice": quote(quote(secret, safe=""), safe=""),
             "json": json.dumps({"k": secret}), "json, not ascii": json.dumps({"k": secret}, ensure_ascii=False)}
    for name, form in forms.items():
        out = s.text(f"before {form} after")
        check(f"{name} form", "__secret.site__" in out and "w+rd" not in out and "ss%2f" not in out.lower(), out)
    nested = s.clean({"a": [secret, {"b": f"x{secret}y"}], secret: 1, "n": 5})
    check("nested values and keys", secret not in json.dumps(nested, ensure_ascii=False) and nested["n"] == 5, nested)
    url = "https://h.example/a?t=" + quote(secret, safe="")
    equal("the placeholder restores to the same URL", s.restore(s.text(url)), url)
    raises("a reference whose secret was not supplied", MissingSecret, lambda: Scrubber().restore(s.text(url)))
    raises("a value too short to scrub safely is refused", ValueError, lambda: Scrubber({"x": "ab"}))
    equal("no secrets, no change", Scrubber().text("plain"), "plain")


@test("C5: atomic write and a lock that never waits")
def _(tmp):
    atomic_write(tmp / "d" / "f", b"one")
    atomic_write(tmp / "d" / "f", b"two")
    equal("content", (tmp / "d" / "f").read_bytes(), b"two")
    equal("no temporary file is left", [p.name for p in (tmp / "d").iterdir()], ["f"])
    lock = Lock(tmp / "l")
    check("first holder", lock.acquire())
    check("same holder again", lock.acquire())
    check("a second holder is refused at once", not Lock(tmp / "l").acquire())
    code = ("import sys; from gunsmith_core.files import Lock; "
            "print(Lock(sys.argv[1]).acquire())")
    run = lambda: subprocess.run(command("probe", code, str(tmp / "l")),
                                 capture_output=True, text=True).stdout.strip()
    equal("another process while held", run(), "False")
    lock.release()
    equal("another process after release", run(), "True")


@test("Identities: normalized URLs")
def _(tmp):
    n = normalize_url
    equal("case, default port, fragment, order, tracking",
          n("HTTPS://Shop.Example:443/A/../b/%7Ex?z=1&utm_source=q&a=2&gclid=9&fbclid=8#top"), "https://shop.example/b/~x?a=2&z=1")
    equal("the path keeps its case and slash", n("http://h.example/A/B/"), "http://h.example/A/B/")
    equal("no path", n("http://h.example"), "http://h.example/")
    equal("blank values stay", n("http://h.example/?a=&b"), "http://h.example/?a=&b=")
    equal("other port stays", n("http://h.example:8080/"), "http://h.example:8080/")
    equal("text outside ASCII", n("http://h.example/타투"), "http://h.example/" + quote("타투"))
    equal("an identity is stable when repeated", n(n("http://h.example/a b".replace(" ", "%20") + "?q=a+b")), n("http://h.example/a%20b?q=a%20b"))
    equal("a sent URL keeps its own query", request_url("http://H.example/a?z=1&a=2&utm_x=3#f"), "http://h.example/a?z=1&a=2&utm_x=3")
    for bad in ("ftp://h.example/", "/relative", "http://u:p@h.example/", "http://h.example/a\\b", "http://h.example/a b", "http://h.example:x/"):
        raises(f"refused: {bad!r}", BadUrl, lambda: n(bad))


@test("Identities: digests and limit groups")
def _(tmp):
    import hashlib
    equal("documented encoding", digest("target", "p", "j", "http://h/타투"),
          hashlib.sha256('[1,"target","p","j","http://h/타투"]'.encode()).hexdigest())
    a = digest("target", "p", "j", "x")
    check("kind, project and job separate keys", len({a, digest("item", "p", "j", "x"), digest("target", "q", "j", "x"), digest("target", "p", "k", "x")}) == 4)
    check("components cannot run together", digest("t", "p", "j", "a", "b") != digest("t", "p", "j", "a,b"))
    equal("a site group has no path or query", site_group("https://Shop.example/a?b=1"), keys.LimitGroup("site:shop.example", "shop.example"))
    g = credential_group("fixture-provider", "main")
    equal("same alias, same budget", g, credential_group("fixture-provider", "main"))
    check("other alias, other budget", g.id != credential_group("fixture-provider", "second").id)
    check("the alias is not in the identifier", "main" not in g.id and len(g.id.split(":")[1]) == 64, g.id)
    raises("no alias", ValueError, lambda: credential_group("fixture-provider", ""))


@test("#9 Scope: parsed parts, not text")
def _(tmp):
    s = Scope(["https://example.com/shop", "http://127.0.0.1:8101/catalog"])
    for url in ("https://example.com/shop", "https://EXAMPLE.com:443/shop/1?x=2", "https://example.com/shop/", "http://127.0.0.1:8101/catalog/a"):
        check(f"allowed: {url}", s.allows(url))
    for url in ("https://example.com.other.invalid/shop", "https://example.com/shopping", "https://example.com/", "http://example.com/shop",
                "https://example.com:8443/shop", "https://example.com/shop/../admin", "https://example.com/shop/%2e%2e/admin",
                "https://example.com@evil.invalid/shop", "https://evil.invalid/https://example.com/shop", "https://example.com\\@evil.invalid/shop",
                "http://127.0.0.1:8102/catalog", "javascript:alert(1)", ""):
        check(f"refused: {url}", not s.allows(url))
    check("covers a narrower scope", s.covers(Scope(["https://example.com/shop/a"])))
    check("does not cover a wider one", not s.covers(Scope(["https://example.com/"])))
    raises("a query in an entry", BadUrl, lambda: Scope(["https://example.com/a?b=1"]))


@test("#15 C7: whole identifiers match, parts of words do not")
def _(tmp):
    o = OptOut(["@Mina.Ink", "https://studio.example/artists/jo", "gone.example"])
    for value in ("mina.ink", "@MINA.ink", "https://insta.example/mina.ink/", "https://insta.example/p?user=mina.ink",
                  "https://studio.example/artists/jo", "https://studio.example/artists/jo/work/1", "http://gone.example/a", {"handle": ["x", "Mina.Ink"]}):
        check(f"matches {value!r}", o.matches(value))
    for value in ("mina.inks", "my mina.ink page", "https://studio.example/artists/joan", "https://studio.example/artists", "https://notgone.example/", "", {"n": 3}):
        check(f"leaves {value!r}", not o.matches(value))
    check("an empty list matches nothing", not OptOut().matches("anything"))
    (tmp / "a.json").write_text(json.dumps({"handles": {"One": {"at": "2026"}}, "note": "text", "urls": ["https://x.example/y"]}))
    loaded = OptOut.load(tmp / "a.json")
    check("object form", loaded.matches("one") and loaded.matches("https://x.example/y/z") and not loaded.matches("text"))
    (tmp / "b.json").write_text('["two"]')
    check("list form", OptOut.load(tmp / "b.json").matches("two"))
    check("a missing file is empty", not OptOut.load(tmp / "none.json"))
    (tmp / "c.json").write_text("{broken")
    raises("a broken file is an error, not an empty list", ValueError, lambda: OptOut.load(tmp / "c.json"))


main()
