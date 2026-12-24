"""Licenses that the index built on 2026-11-28 calls permissive and are not clearly so, put right
as it is served.

That index was resolved before a license file's own terms were read (Dify's conditions on top of
the Apache License) and before a package's default license stopped winning over its repository's
(`ISC` in an AGPL project). corrections.json is what the resolver now says of those files: it was
run again over the evidence in the index, with each license file read again at its pinned commit.

They apply to that index alone, by its stage key: one built since is right without them. When one
is served, delete this module, corrections.json, and their uses in search.py.
"""

import json
from dataclasses import dataclass
from importlib.resources import files
from typing import Any


@dataclass(frozen=True)
class Correction:
    """What to say of the files of a repository under a path that had a license at a level."""

    repo: str
    under: str  # a directory or a file; "" is the whole repository
    was: str
    level: str
    was_choices: list[list[str]]
    expression: str
    choices: list[list[str]]
    shareable: bool
    conflict: bool
    read: dict[str, str]  # what its license files say, by path, where the index has it wrong
    nearest: dict[str, str]  # license files the index has no word of, closer than those it has

    def covers(self, path: str, expression: str | None, level: str) -> bool:
        inside = not self.under or path == self.under or path.startswith(f"{self.under}/")
        return inside and (expression, level) == (self.was, self.level)

    def evidence(self, found: list[dict[str, str]]) -> list[dict[str, str]]:
        if self.nearest:
            files = [
                {"kind": "license_file", "path": p, "expression": e}
                for p, e in self.nearest.items()
            ]
            return files + [e for e in found if e["kind"] != "license_file"]
        return [
            {**e, "expression": self.read.get(e.get("path", ""), e["expression"])} for e in found
        ]


def load(stage_key: str | None) -> dict[str, list[Correction]]:
    """The corrections of the index with that stage key, by repository."""
    data: dict[str, Any] = json.loads(
        files("provgrep").joinpath("corrections.json").read_text(encoding="utf-8")
    )
    if data["stage_key"] != stage_key:
        return {}
    licenses = data["licenses"]
    return {
        repo: [
            Correction(
                repo,
                entry["under"],
                entry["was"][0],
                entry["was"][1],
                licenses[entry["was"][0]]["choices"],
                entry["license"],
                licenses[entry["license"]]["choices"],
                licenses[entry["license"]]["shareable"],
                entry["conflict"],
                known["read"],
                entry.get("license_files", {}),
            )
            for entry in known["files"]
        ]
        for repo, known in data["repos"].items()
    }
