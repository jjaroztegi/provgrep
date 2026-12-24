import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest

from provgrep import corrections, search
from provgrep.attribution import reuse_snippet

UNCLEAR = "MIT AND LicenseRef-scancode-unknown"
PICTURE = corrections.Correction(
    repo="acme/big",
    under="src",
    was=("MIT", "B"),
    expression=UNCLEAR,
    level="C",
    choices=[["LicenseRef-scancode-unknown", "MIT"]],
    shareable=False,
    conflict=True,
    evidence=[
        {"kind": "license_file", "path": "LICENSE", "expression": "MIT"},
        {"kind": "reserved_directory", "path": "src", "expression": "LicenseRef-scancode-unknown"},
    ],
    words=["src"],
    terms=["mit"],
)


def _corrected(
    index: search.Index, monkeypatch: pytest.MonkeyPatch, *made: corrections.Correction
) -> search.Index:
    monkeypatch.setattr(corrections, "load", lambda path: ({"acme/big": list(made)}, len(made)))
    return search.Index(index.path)


def test_a_corrected_file(index: search.Index, monkeypatch: pytest.MonkeyPatch) -> None:
    corrected = _corrected(index, monkeypatch, PICTURE)
    # It passes no license filter, and is found at the level it is put at, not at its old one.
    for before, after, filters in (
        (1, 0, {}),
        (1, 0, {"licenses": ["MIT"]}),
        (1, 0, {"licenses": "any", "project": "MIT"}),
        (1, 1, {"licenses": "any"}),
        (1, 0, {"licenses": "any", "levels": ["B"]}),
        (0, 1, {"licenses": "any", "levels": ["C"]}),
        (1, 1, {"licenses": "any", "levels": ["B", "C"]}),
        (0, 0, {"levels": ["C"]}),
    ):
        totals = [ix.search("visual", **filters).total for ix in (index, corrected)]
        assert totals == [before, after], filters
    # It is shown as what it is, with what sets it apart, and linked to: so is its list of copies.
    found = corrected.search("picture", licenses="any").results
    (picture,) = [r for r in found if r.location.path == "src/pic.c"]
    license = picture.location.license
    assert (license.expression, license.level, license.permissive) == (UNCLEAR, "C", False)
    assert license.evidence[1:3] == PICTURE.evidence  # after the header it has
    assert picture.code is None
    assert reuse_snippet(picture) is None
    snippet = corrected.snippet(picture.id)
    assert snippet is not None
    vendored, own = snippet.copies
    assert (vendored.license.permissive, own.license.permissive) == (True, False)
    # Another license or level in the same directory is not what was corrected.
    assert corrected.search("fill", licenses=["GPL-2.0-or-later"]).total == 1


def test_every_page_has_the_same_total(
    index: search.Index, monkeypatch: pytest.MonkeyPatch
) -> None:
    corrected = _corrected(index, monkeypatch, PICTURE)
    pages = [
        corrected.search(
            "window_picture fill", licenses=["MIT", "GPL-2.0-or-later"], limit=1, offset=offset
        )
        for offset in (0, 1, 100)
    ]
    assert [page.total for page in pages] == [1, 1, 1]
    assert [r.location.path for page in pages for r in page.results] == ["src/fill.c"]


def test_copies_are_counted_by_their_corrected_license(
    index: search.Index, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The two copies of the picture were under MIT and BSD-3-Clause. Put under one license they
    # differ no more; the count is of every copy, however few are asked for.
    vendored = replace(
        PICTURE, under="third_party", was=("BSD-3-Clause", "C"), words=["x"], terms=[]
    )
    picture = index.search("picture").results[0]
    assert picture.licenses == 2
    for made, licenses in (((PICTURE,), 2), ((PICTURE, vendored), 1)):
        monkeypatch.setattr(corrections, "load", lambda path, made=made: ({"acme/big": made}, 1))
        snippet = search.Index(index.path).snippet(picture.id, copies=0)
        assert snippet is not None
        assert snippet.result.licenses == licenses


def test_corrections_are_for_one_index(
    index: search.Index, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = corrections._data()
    (tmp_path / "manifest.json").write_text(json.dumps({"built": "before", "stage_key": "x"}))
    # An index resolved with the new rules needs none, and does not read them.
    monkeypatch.setattr(corrections, "_data", lambda: 1 / 0)
    assert corrections.load(index.path) == ({}, 0)
    # One that is not, and is not the index they are for, is refused.
    monkeypatch.setattr(corrections, "_data", lambda: data)
    with pytest.raises(ValueError, match="build it again"):
        corrections.load(tmp_path)
    # The one they are for has them all, or does not open.
    sha256 = hashlib.sha256((tmp_path / "manifest.json").read_bytes()).hexdigest()
    monkeypatch.setattr(corrections, "_data", lambda: {**data, "manifest": sha256})
    known, functions = corrections.load(tmp_path)
    assert functions == data["functions"] > 200_000
    for repo, path, license, level in (
        ("langgenius/dify", "api/app.py", "Apache-2.0", "C"),
        ("different-ai/openwork", "ee/apps/den-api/src/mcp/agent.ts", "MIT", "C"),
        ("pathwaycom/pathway", "build.rs", "Apache-2.0", "C"),
        ("firecrawl/firecrawl", "apps/api/src/index.ts", "ISC", "C"),
        ("novuhq/novu", "enterprise/workers/socket/src/index.ts", "MIT", "C"),
        ("mumble-voip/mumble", "3rdparty/pulseaudio/pulse/introspect.h", "BSD-3-Clause", "C"),
    ):
        (made,) = [c for c in known[repo] if c.covers(path, license, level)]
        assert made.expression != license
    assert not any(c.shareable for c in known["different-ai/openwork"])
    monkeypatch.setattr(corrections, "load", lambda path: ({"acme/big": [PICTURE]}, 2))
    with pytest.raises(ValueError, match="for 2 functions, not 1"):
        search.Index(index.path)
