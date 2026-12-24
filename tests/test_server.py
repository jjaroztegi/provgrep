import json
import re
from dataclasses import replace

import pytest
from starlette.testclient import TestClient
from tree_sitter import Parser
from tree_sitter_language_pack import get_language

from provgrep import chunks, search, server
from provgrep.attribution import reuse_snippet


def test_api(index: search.Index) -> None:
    client = TestClient(server.app(index))
    found = client.get("/api/search", params={"q": "fill", "license": "any", "level": "X"}).json()
    assert (found["total"], found["results"][0]["code"]) == (1, None)
    gpl = client.get("/api/search", params={"q": "fill", "license": "GPL-2.0-or-later"}).json()
    assert gpl["results"][0]["location"]["license"]["expression"] == "GPL-2.0-or-later"
    picture = client.get("/api/search", params={"q": "picture"}).json()["results"][0]
    copies = client.get(f"/api/snippets/{picture['id']}").json()["copies"]
    assert len(copies) == 2
    one = client.get(f"/api/snippets/{picture['id']}", params={"copies": "1"}).json()
    assert (len(one["copies"]), one["result"]["copies"]) == (1, 2)
    none = client.get(f"/api/snippets/{picture['id']}", params={"copies": "0"}).json()
    assert (none["copies"], none["result"]["copies"]) == ([], 2)
    for wanted in ("-1", "²", "9" * 5000):  # int() refuses the last two
        bad = client.get(f"/api/snippets/{picture['id']}", params={"copies": wanted})
        assert bad.status_code == 400
    assert client.get("/api/search", params={"q": "x", "page": "0"}).status_code == 400
    assert client.get("/api/snippets/nope").status_code == 404


def test_pages(index: search.Index) -> None:
    client = TestClient(server.app(index))
    home = client.get("/").text
    assert "What should the code do?" in home
    page = client.get("/", params={"q": "create picture"}).text
    assert "<mark>XRenderCreatePicture</mark>" in page
    assert '<span class="k">return</span>' in page  # the code is coloured by its syntax
    assert "Copyright (c) 2020 Acme" in page
    assert "Same code in 2 places" in page
    withheld = client.get("/", params={"q": "fill", "license": "any", "level": "X"}).text
    assert "The code is not shown here" in withheld
    assert "XRenderFillRectangle" not in withheld
    assert 'value="X" form="search" checked' in withheld  # the filters say what was asked for
    assert 'href="/api/search?q=fill&amp;license=any&amp;level=X"' in withheld
    allowed = client.get(
        "/", params={"q": "fill", "license": "allowed", "allowed": "GPL-2.0-or-later"}
    )
    assert "src/fill.c" in allowed.text
    partial = client.get("/", params={"q": "picture", "partial": "1"}).text
    assert "<html" not in partial
    assert "src/pic.c" in partial
    hostile = client.get("/", params={"q": "<script>alert(1)</script>"}).text
    assert "<script>alert(1)</script>" not in hostile
    picture = index.search("picture").results[0]
    copies = client.get(f"/s/{picture.id}").text
    assert "third_party/x/pic.h" in copies
    assert client.get("/s/nope").status_code == 404
    assert "What should the code do" not in client.get("/", params={"partial": "1"}).text
    assert "Real code for what you want to do" in client.get("/", params={"partial": "1"}).text
    assert client.get("/", params={"q": "x", "page": "1_0"}).status_code == 400
    fits = client.get("/", params={"q": "fill", "license": "compatible", "project": "GPL-3.0-only"})
    assert "Fits a project under GPL-3.0-only" in fits.text
    assert "src/fill.c" in fits.text  # GPL-2.0-or-later goes into GPL-3.0-only
    assert client.get("/", params={"q": "fill", "license": "compatible"}).status_code == 400
    with TestClient(server.app(index)) as live:  # runs the lifespan MCP needs
        assert live.get("/mcp").status_code == 405
        assert live.delete("/mcp").status_code == 405


def test_mcp_behind_proxy(index: search.Index) -> None:
    client_info = {"name": "test", "version": "0"}
    params = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": client_info}
    initialize = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params}
    accept = {"accept": "application/json, text/event-stream"}
    proxied = server.app(index, "0.0.0.0", public="https://search.example")
    with TestClient(proxied, base_url="https://search.example") as client:
        answer = client.post("/mcp", json=initialize, headers=accept)
        assert answer.status_code == 200
        assert "true" not in json.dumps(answer.json()["result"]["capabilities"])  # nothing changes
        page = {**accept, "origin": "https://elsewhere.example"}  # a page's script, rebinding
        assert client.post("/mcp", json=initialize, headers=page).status_code == 403
    with TestClient(server.app(index), base_url="https://search.example") as client:
        assert client.post("/mcp", json=initialize, headers=accept).status_code == 421
    with pytest.raises(ValueError, match="--public"):
        server.app(index, "0.0.0.0")


def test_attribution(index: search.Index) -> None:
    picture = index.search("picture").results[0]
    assert picture.code is not None
    assert reuse_snippet(picture) == (
        "// SPDX-SnippetBegin\n"
        "// SPDX-SnippetCopyrightText: 2020 Acme\n"
        "// SPDX-License-Identifier: MIT\n"
        f"// Source: {picture.location.url}\n"
        f"{picture.code.rstrip()}\n"
        "// SPDX-SnippetEnd\n"
    )
    (unlicensed,) = [
        r for r in index.search("fill", licenses="any").results if r.location.repo == "acme/small"
    ]
    assert reuse_snippet(unlicensed) is None


def test_attribution_is_a_comment_in_every_language(index: search.Index) -> None:
    picture = index.search("picture").results[0]
    hostile = ["Acme *) let x = 1 (*", "Acme (*", 'Acme "', "Acme {|", "(*) Acme *", "A\nlet x = 1"]
    hostile.append("Acme\u2028let x = 1")  # a line break in JavaScript
    license = replace(picture.location.license, notices=hostile)
    location = replace(picture.location, license=license)

    def parsed(language: str, code: str) -> list[tuple[str, str]]:
        snippet = reuse_snippet(replace(picture, language=language, code=code, location=location))
        assert snippet is not None
        parser = Parser(get_language(chunks.LANGUAGES[language].grammar))
        root = parser.parse(snippet.encode()).root_node
        assert not root.has_error, (language, snippet)
        return [(n.type, (n.text or b"").decode()) for n in root.children]

    for language in chunks.LANGUAGES:
        kinds = {kind for kind, _ in parsed(language, "")}
        assert all("comment" in kind for kind in kinds), (language, kinds)
    # The code between the comments is all that is left when they are taken out.
    for language, code in (("ocaml", "let x = 1"), ("lua", "x = 1"), ("javascript", "let x = 1;")):
        assert [t for k, t in parsed(language, code) if "comment" not in k] == [code]


def test_public_serving_guards(index: search.Index, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "BURST", 3)
    monkeypatch.setattr(server, "RATE", 0.001)  # none come back during the test
    client = TestClient(server.app(index))
    page = client.get("/", params={"q": "picture"})
    csp = page.headers["content-security-policy"]
    assert "script-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "font-src 'self'" in csp  # the site's own fonts, and no one else's
    assert page.headers["referrer-policy"] == "no-referrer"
    assert [client.get("/api/search", params={"q": "x"}).status_code for _ in range(3)] == [
        200,
        200,
        429,  # the page above spent one
    ]
    busy = client.get("/", params={"q": "picture"})
    assert busy.status_code == 429
    assert int(busy.headers["retry-after"]) > 0
    assert "nosniff" in busy.headers["x-content-type-options"]
    assert client.get("/static/site.css").status_code == 200  # not a search
    assert client.get("/static/fonts/iosevka-400.woff2").status_code == 200
    assert client.get("/healthz").json()["index_built"] == "test"  # the fixture's build
    for path in ("/robots.txt", "/sitemap.xml", "/opensearch.xml", "/favicon.ico"):
        assert client.get(path).status_code == 200  # not searches either


def test_what_crawlers_and_browsers_get(index: search.Index) -> None:
    client = TestClient(server.app(index, public="https://search.example/"))
    robots = client.get("/robots.txt").text
    assert "Allow: /$\nAllow: /about$\nAllow: /static/" in robots
    assert robots.endswith("Disallow: /\nSitemap: https://search.example/sitemap.xml\n")
    assert "<loc>https://search.example/about</loc>" in client.get("/sitemap.xml").text
    opensearch = client.get("/opensearch.xml").text
    assert 'template="https://search.example/?q={searchTerms}"' in opensearch
    home = client.get("/").text
    assert "<title>provgrep | copy-paste, with receipts</title>" in home
    assert '<link rel="canonical" href="https://search.example/">' in home
    assert '"url": "https://search.example/"' in home  # the site's name, for search engines
    found = client.get("/", params={"q": "<b>picture</b>"}).text
    assert "<title>&lt;b&gt;picture&lt;/b&gt; | provgrep</title>" in found
    assert '<meta property="og:title" content="&lt;b&gt;picture&lt;/b&gt; | provgrep">' in found
    assert '<meta name="robots" content="noindex">' in found
    css = re.search(r'href="(/static/site\.css\?v=\w+)"', home)
    assert css is not None
    assert "immutable" in client.get(css[1]).headers["cache-control"]
    assert "immutable" not in client.get("/static/site.css").headers["cache-control"]
    lost = client.get("/no/such/page")
    assert lost.status_code == 404
    assert "Nothing is at this address" in lost.text


def test_indexnow_key(index: search.Index) -> None:
    key = "0123abcd-ef"
    client = TestClient(server.app(index, indexnow_key=key))
    answer = client.get(f"/{key}.txt")
    assert (answer.text, answer.headers["content-type"]) == (key, "text/plain; charset=utf-8")
    robots = client.get("/robots.txt").text
    assert "Disallow: /*?*.txt$\nAllow: /*.txt$\nDisallow: /" in robots  # never a search
    assert key not in robots
    without = TestClient(server.app(index))
    assert without.get(f"/{key}.txt").status_code == 404
    assert "*.txt" not in without.get("/robots.txt").text
    with pytest.raises(ValueError, match="IndexNow key"):
        server.app(index, indexnow_key="../secret")


def test_about_says_what_is_kept(index: search.Index) -> None:
    page = TestClient(server.app(index)).get("/about").text
    assert "keeps no log of what is searched" in page
    assert "served through Cloudflare" in page
    assert "template=removal.yml" in page


def test_every_language_indexed_can_be_asked_for() -> None:
    from typing import get_args

    from provgrep import chunks, mcp_server

    indexed = {language.name for language in chunks.LANGUAGES.values()}
    assert set(server.LANGUAGES) == indexed
    assert list(server.LANGUAGES) == sorted(server.LANGUAGES)  # the filter shows the keys
    assert set(get_args(mcp_server.Language)) == indexed
