"""Licenses that the index built on 2026-11-28 calls permissive and are not clearly so, put right
as it is served.

That index was resolved before a license file's own terms were read (Dify's conditions on top of
the Apache License), before a package's default license stopped winning over its repository's
(`ISC` in an AGPL project) and before a notice behind an include guard was. corrections.json is
what the resolver now says of those files: it was run again over the evidence in the index, with
each license file and header read again at its pinned commit.

They are for that index alone, by the hash of its manifest. An index resolved with the new rules
says so in its manifest and needs none; any other is refused, since nothing says what is wrong in
it. Once an index built since is served, delete this module, corrections.json, and their uses in
search.py.
"""

import hashlib
import json
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Correction:
    """What to say of the files of a repository under a path that had a license at a level."""

    repo: str
    under: str  # a directory or a file; "" is the whole repository
    was: tuple[str, str]  # license and level
    expression: str
    level: str
    choices: list[list[str]]
    shareable: bool
    conflict: bool
    evidence: list[dict[str, str]]  # in place of what the index has from license files
    words: list[str]  # of the path, that find these files in the lexical index
    terms: list[str]  # license terms, for when the words find others too
    notices: list[str] | None = None  # None: those the index has

    def covers(self, path: str, expression: str | None, level: str) -> bool:
        inside = not self.under or path == self.under or path.startswith(f"{self.under}/")
        return inside and (expression, level) == self.was


def _data() -> dict[str, Any]:
    text = files("provgrep").joinpath("corrections.json").read_text(encoding="utf-8")
    data: dict[str, Any] = json.loads(text)
    return data


def load(index: Path) -> tuple[dict[str, list[Correction]], int]:
    """The corrections of an index, by repository, and how many functions they must find in it."""
    manifest = (index / "manifest.json").read_bytes()
    if "license_rules" in json.loads(manifest):
        return {}, 0
    data = _data()
    if data["manifest"] != hashlib.sha256(manifest).hexdigest():
        raise ValueError(
            f"{index} was resolved with license rules that call some restricted code permissive,"
            " and there are no corrections for it: build it again"
        )
    licenses = data["licenses"]
    return {
        repo: [
            Correction(
                repo,
                entry["under"],
                (entry["was"][0], entry["was"][1]),
                entry["license"],
                entry["level"],
                licenses[entry["license"]]["choices"],
                licenses[entry["license"]]["shareable"],
                entry["conflict"],
                entry["evidence"],
                entry["words"],
                entry.get("terms", []),
                entry.get("notices"),
            )
            for entry in entries
        ]
        for repo, entries in data["repos"].items()
    }, data["functions"]
