import json

import pytest

from provgrep import corrections, search

UNCLEAR = "MIT AND LicenseRef-scancode-unknown"
KEY = "4a0e48b16d9dca93"  # of the index built on 2026-11-28


def test_a_corrected_file_passes_no_license_filter(
    index: search.Index, monkeypatch: pytest.MonkeyPatch
) -> None:
    def total(**filters: str | list[str]) -> int:
        return search.Index(index.path).search("picture", **filters).total  # type: ignore[arg-type]

    asked: list[dict[str, str | list[str]]] = [{}, {"licenses": ["MIT"]}]
    asked.append({"licenses": "any", "project": "MIT"})
    assert [total(**filters) for filters in asked] == [1, 1, 1]
    was = {"was": "MIT", "level": "B", "was_choices": [["MIT"]], "read": {}}
    correction = corrections.Correction(
        repo="acme/big",
        under="src",
        **was,  # type: ignore[arg-type]
        expression=UNCLEAR,
        choices=[["LicenseRef-scancode-unknown", "MIT"]],
        shareable=True,
        conflict=False,
        nearest={"src/LICENSE": UNCLEAR},
    )
    monkeypatch.setattr(corrections, "load", lambda key: {"acme/big": [correction]})
    assert [total(**filters) for filters in asked] == [0, 0, 0]
    # Found when any license will do, and shown as what it is: so are its lists of copies.
    corrected = search.Index(index.path)
    found = corrected.search("picture", licenses="any").results
    (picture,) = [r for r in found if r.location.path == "src/pic.c"]
    license = picture.location.license
    assert (license.expression, license.level, license.permissive) == (UNCLEAR, "C", False)
    assert ("src/LICENSE", UNCLEAR) in [(e["path"], e["expression"]) for e in license.evidence]
    snippet = corrected.snippet(picture.id)
    assert snippet is not None
    vendored, own = snippet.copies
    assert (vendored.license.permissive, own.license.permissive) == (True, False)
    # Another license or level in the same directory is not what was corrected.
    assert corrected.search("fill", licenses=["GPL-2.0-or-later"]).total == 1
    # Corrected files that fill the results do not leave the page without the ones after them.
    monkeypatch.setattr(search, "RERANK", 0)
    allowed = ["MIT", "GPL-2.0-or-later"]
    first = corrected.search("window_picture fill", licenses="any", limit=1).results[0]
    assert first.id == picture.id
    page = corrected.search("window_picture fill", licenses=allowed, limit=1)
    assert [r.location.path for r in page.results] == ["src/fill.c"]
    assert page.total == 1


def test_corrections_are_for_one_index() -> None:
    assert corrections.load("an index built since") == {}
    assert corrections.load(None) == {}
    known = corrections.load(KEY)
    dify = next(c for c in known["langgenius/dify"] if c.covers("api/app.py", "Apache-2.0", "C"))
    assert "LicenseRef-scancode-unknown" in dify.expression
    assert not any(c.expression == c.was for found in known.values() for c in found)
    assert json.dumps([c.evidence([]) for found in known.values() for c in found])
