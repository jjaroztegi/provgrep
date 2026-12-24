"""The license of each code file in a source tree, and the evidence it was resolved from.

Evidence, most specific first: the file's own header (a notice or SPDX tag in its leading comments
or module docstring), the nearest license file in an enclosing directory, and the nearest package
manifest. The level says how much of it agrees:

- A: the file's own header.
- B: the nearest license file and the nearest manifest name the same licenses.
- C: one source only, or the two disagree; the deeper one wins, and at equal depth the license
  file, because it holds the text rather than a name.
- X: nothing. All rights reserved until shown otherwise.

What the evidence leaves unclear is never permissive. A license file that adds terms of its own to
a permissive license gets `AND LicenseRef-scancode-unknown`; so does the code it puts under terms
kept elsewhere (`ee/`), whatever a nearer file says. A permissive manifest does not lift the
copyleft or commercial license of the repository around it: `npm init` writes `ISC` unasked. The
two are then ANDed.

Licenses are as detected, never concluded: a label is what the evidence says, not legal advice.

Notices go with the license: the copyright statements in the file's header, or else in the license
files it falls under, without email addresses.
"""

import contextlib
import email.parser
import re
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from functools import cache, lru_cache
from operator import or_
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

from cluecode.copyrights import detect_copyrights_from_lines
from license_expression import LicenseWithExceptionSymbol, Licensing, get_spdx_licensing
from licensedcode.cache import get_index, get_licenses_db
from scancode.api import get_licenses, get_package_data

from provgrep import read_text, without_emails
from provgrep.chunks import VENDORED_DIRS

_HASH = ("#",)
_SLASH = ("//",)
_C_BLOCK = (("/*", "*/"),)
_DOCSTRING = (('"""', '"""'), ("'''", "'''"))

# Line-comment markers and block delimiters by suffix: the files we resolve, and how their
# header ends. `#` is not a comment in C (`#include`), so a C header ends at the first directive.
_COMMENTS: dict[str, tuple[tuple[str, ...], tuple[tuple[str, str], ...]]] = {
    **dict.fromkeys((".py", ".pyi", ".pyx", ".pxd"), (_HASH, _DOCSTRING)),
    **dict.fromkeys((".sh", ".bash", ".rb", ".pl", ".r"), (_HASH, ())),
    **dict.fromkeys((".c", ".h", ".cc", ".cpp", ".cxx", ".c++"), (_SLASH, _C_BLOCK)),
    **dict.fromkeys((".hh", ".hpp", ".hxx", ".h++"), (_SLASH, _C_BLOCK)),
    **dict.fromkeys((".java", ".kt", ".scala", ".swift", ".cs", ".go", ".rs"), (_SLASH, _C_BLOCK)),
    **dict.fromkeys((".js", ".mjs", ".cjs", ".jsx"), (_SLASH, _C_BLOCK)),
    **dict.fromkeys((".ts", ".mts", ".cts", ".tsx"), (_SLASH, _C_BLOCK)),
    **dict.fromkeys((".lua", ".tl"), (("--",), (("--[[", "]]"),))),
    ".zig": (_SLASH, ()),
    **dict.fromkeys((".odin", ".jai", ".vala"), (_SLASH, _C_BLOCK)),
    **dict.fromkeys((".c3", ".c3i"), (_SLASH, (("/*", "*/"), ("<*", "*>")))),
    ".d": (_SLASH, (("/*", "*/"), ("/+", "+/"))),
    ".nim": (_HASH, (("##[", "]##"), ("#[", "]#"))),
    ".jl": (_HASH, (("#=", "=#"),)),
    **dict.fromkeys((".adb", ".ada"), (("--",), ())),
    **dict.fromkeys((".pas", ".pp", ".dpr", ".lpr"), (_SLASH, (("{", "}"), ("(*", "*)")))),
    **dict.fromkeys((".f90", ".f95", ".f03", ".f08"), (("!",), ())),
    # Fixed form: a C or * in the first column, which a stripped line cannot tell from code
    # starting with c. The few lines it may take past a header are code ScanCode finds nothing in.
    **dict.fromkeys((".f", ".for"), (("!", "C", "c", "*"), ())),
    ".erl": (("%",), ()),
    ".hs": (("--",), (("{-", "-}"),)),
    ".ml": ((), (("(*", "*)"),)),
    ".rkt": (("#lang", ";"), (("#|", "|#"),)),  # `#lang racket` comes first, the notices after
    **dict.fromkeys((".lisp", ".lsp"), ((";",), (("#|", "|#"),))),
    **dict.fromkeys(
        (".glsl", ".vert", ".frag", ".geom", ".comp", ".tesc", ".tese", ".vs", ".fs"),
        (_SLASH, _C_BLOCK),
    ),
}
CODE_SUFFIXES = frozenset(_COMMENTS)
# What opens a C header before or after its notice: `#pragma once`, or `#ifndef X` and `#define X`.
_GUARD = re.compile(
    r"#\s*(?:pragma\s+once|ifndef\s+(\w+)|if\s+!\s*defined\s*\(?\s*(\w+)\s*\)?|define\s+(\w+)(?:\s+1)?)"
    r"\s*(?://.*|/\*.*\*/)?"
)
# Block comments that nest, by suffix: one inside another ends at the outer one's end.
_NESTED = {
    ".d": "/+",
    ".nim": "#[",  # and ##[
    ".jl": "#=",
    ".hs": "{-",
    ".ml": "(*",
    **dict.fromkeys((".rkt", ".lisp", ".lsp"), "#|"),
}

# LICENSE, LICENSE-MIT, COPYING.LESSER, ... A LICENSES/ directory holds texts that other files
# refer to (REUSE, bundled third-party texts), not a license for its directory.
_LEGAL_NAME = re.compile(r"(licen[cs]e|copying|copyright|unlicense)([._-].*)?", re.IGNORECASE)
MANIFESTS = frozenset(
    {"pyproject.toml", "setup.cfg", "setup.py", "PKG-INFO", "package.json", "Cargo.toml"}
)
# Only headers that mention a license are worth a ScanCode pass.
_HINT = re.compile(
    r"spdx-license-identifier|licen[cs]|copyright|\(c\)|permission is hereby granted"
    r"|redistribution and use|general public|public domain",
    re.IGNORECASE,
)
_COPYRIGHT = re.compile(r"copyright|\(c\)|©", re.IGNORECASE)
_GNU_VERSION = re.compile(r"-(only|or-later)$")
_MAX_SCAN = 1 << 20  # larger files are generated or minified, and slow to scan
PERMISSIVE_CATEGORIES = frozenset({"Permissive", "Public Domain"})
# Licenses that let code be copied and passed on, with conditions or without.
SHAREABLE_CATEGORIES = PERMISSIVE_CATEGORIES | {"Copyleft", "Copyleft Limited", "Free Restricted"}

# In an index's manifest: the rules its licenses were resolved with. An index without it was made
# with those that called code under added conditions permissive.
RULES = 2
UNKNOWN = "LicenseRef-scancode-unknown"  # terms that no license ScanCode knows explains
# Wording that forbids or demands something, or sells a license. It is looked for only in what is
# left of a license file without the licenses recognized in it, and only when there is much left:
# most of what is left elsewhere is names, titles and lists of bundled code.
_CONDITION = re.compile(
    r"\b(?:may|must) not\b(?! use this \w+ except in compliance)|\bmay only\b"
    r"|\bmust (?:be(?! (?:included|preserved|retained))|include|acknowledge|retain|obtain)\b"
    r"|\bcannot (?:use|copy|modify|(?:re)?distribute)|\bprohibited\b|not (?:permit|allow)"
    r"|no (?:licen[cs]e|permission|rights?) (?:is|are) (?:\w+ )?granted"
    r"|commercial (?:licen[cs]e|agreement|use)\b|(?:not for|non-?)(?: any)? ?commercial"
    r"|personal (?:use|benefit)|enterprise (?:edition|licen[cs]e)|proprietary|source.available"
    r"|commons clause|(?:additional|special) (?:conditions|terms)"
    r"|(?:additional|following) restrictions|不得|必须|禁止|商业|商用",
    re.IGNORECASE,
)
# Wording that forbids the use of the code outright, however short: it is looked for in all the
# words of a license file, one space between them, and counts when no license recognized there has
# it. In English, and a few words of Chinese and Spanish; nothing else is understood.
_NAMES = r"(?!(?:\w+ ){0,8}(?:names?|logos?|trademarks?|marks?|brand\w*|except|unless)\b)"
_PROHIBITION = re.compile(
    r"\b(?:commercial (?:use|usage|purposes?)\b(?: \w+){0,6}?"
    r" (?:prohibited|forbidden|not (?:allowed|permitted))"
    r"|(?:no|not for(?: any)?) commercial (?:use|usage|purposes?)"
    r"|(?:non ?commercial|personal|educational|evaluation)(?: \w+){0,3} (?:use|purposes?) only"
    r"|only for (?:non ?commercial|personal|educational|evaluation)"
    rf"|you (?:may|can|must|shall) ?not {_NAMES}(?:\w+ ){{0,3}}?"
    r"(?:use|sell|resell|copy|modify|distribute|redistribute|sublicense)"
    r"|(?:may|can|must|shall) ?not be (?:sold|resold|copied|modified|distributed|redistributed)"
    r"|requires? an? (?:\w+ )?(?:paid|commercial|enterprise)"
    r" (?:subscription|licen[cs]e|agreement))\b"
    r"|禁止\s?(?:用于\s?)?商|不得\s?(?:用于\s?)?商|\bprohibid[oa]\b",
    re.IGNORECASE,
)
_WORD = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]|\w+")  # each character, in Chinese and Japanese
_MAX_LEFT = 20  # words left of a license file that are not terms of its own, whatever they say
_BLOCK = re.compile(r"\n\s*\n|\n(?=\s*(?:[-*+•]|\d+[.)]|\(?[a-z][.)])\s)")  # paragraphs, list items
# How an open-core license file puts a directory under other terms.
_OTHER_TERMS = re.compile(
    r"licen[cs]e (?:defined below|(?:defined|located|found) in)|content that resides under"
    r"|enterprise|commercial|proprietary licen|source.available|polyform|business source"
    r"|not licen[cs]ed under|all rights reserved",
    re.IGNORECASE,
)
_OUTSIDE = re.compile(r"\b(outside|except|exception|other than)\b", re.IGNORECASE)
# The rest of the list such files copy from one another. ScanCode reads a commercial license in it.
_TEMPLATE = re.compile(
    r"\W*(portions of [^.]* licen[cs]ed as follows"
    r"|all third.party components incorporated|content outside of the above)",
    re.IGNORECASE,
)
# Where the list goes back to the license of everything else.
_REMAINDER = re.compile(r"\boutside of the above", re.IGNORECASE)
_URL = re.compile(
    r"https?://(?:github\.com/[^/\s]+/[^/\s]+/tree/[^/\s]+(/[^\s)\]>\"']+))?[^\s)\]>\"']*"
)
# "packages/backend", the "wl" directory, src/pro/, /ee; but not and/or.
_DIRECTORY = re.compile(
    r"""["'`“\u2018]([\w.@*-]*/[\w.@*/-]*|[\w.@-]+(?=["'`”\u2019]\s+(?:director|folder)))["'`”\u2019]"""
    r"""|(?<![\w.@*/-])((?:[\w.@*-]+/)+(?![\w.@*-])|/[\w.@*/-]+)"""
)


@dataclass(frozen=True)
class Evidence:
    kind: str  # "header", "license_file", "manifest", or "reserved_directory" by a license file
    path: str  # where in the tree it was found
    expression: str


@dataclass(frozen=True)
class Resolution:
    expression: str | None
    level: str
    evidence: tuple[Evidence, ...]
    conflict: bool  # some evidence named other licenses
    notices: tuple[str, ...] = ()  # copyright statements


@dataclass(frozen=True)
class _Scope:
    depth: int
    expression: str
    evidence: tuple[Evidence, ...]
    notices: tuple[str, ...] = ()
    reserved: tuple[str, ...] = ()  # directories under it that its license files exclude
    terms: tuple[str, ...] = ()  # the license files those directories are under


class _Read(NamedTuple):
    """What a license file or a manifest says."""

    expression: str | None
    notices: tuple[str, ...] = ()
    reserved: tuple[str, ...] = ()
    terms: tuple[str, ...] = ()


@cache
def licensing() -> Licensing:
    return get_spdx_licensing()


def header_end(text: str, suffix: str) -> int:
    """Last line (1-based) of the leading comments and module docstring; 0 if there are none."""
    markers, blocks = _COMMENTS[suffix]
    end = 0
    block: tuple[str, str] | None = None  # the one the line is in
    depth = 0
    guard = None  # the macro of the include guard
    for n, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if block is not None:
            end = n
            depth += _opened(block, s, suffix)
            if depth <= 0:
                block = None
            continue
        if not s or (n == 1 and s.startswith("#!")):
            continue
        body = s[1:] if s[:1] in "rRuU" and s[1:4] in ('"""', "'''") else s
        block = next((b for b in blocks if body.startswith(b[0])), None)
        if block is not None:
            end = n
            depth = 1 + _opened(block, body[len(block[0]) :], suffix)
            if depth <= 0:
                block = None
        elif s.startswith(markers):
            end = n
        elif markers != _HASH and (opens := _GUARD.fullmatch(s)):
            tested, defined = opens[1] or opens[2], opens[3]
            if defined and defined != guard:
                break
            guard = tested or guard
        else:
            break
    return end


def _opened(block: tuple[str, str], text: str, suffix: str) -> int:
    """How many of a block comment the text opens, less how many it closes; one that does not
    nest closes at its first end."""
    if suffix in _NESTED and _NESTED[suffix] in block[0]:
        return text.count(block[0]) - text.count(block[1])
    return -int(block[1] in text)


def evidence_file(rel: PurePosixPath) -> bool:
    """A license file or a manifest: what resolve_tree reads besides code."""
    return rel.name in MANIFESTS or _license_file_name(rel)


def _license_file_name(rel: PurePosixPath) -> bool:
    return bool(_LEGAL_NAME.fullmatch(rel.name)) and rel.parent.name.lower() != "licenses"


def resolve_tree(root: Path) -> dict[str, Resolution]:
    """Resolve every code file under root, keyed by its path relative to root."""
    code: list[PurePosixPath] = []
    legal: list[PurePosixPath] = []
    manifests: list[PurePosixPath] = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        rel = PurePosixPath(path.relative_to(root).as_posix())
        if ".git" in rel.parts:
            continue
        if rel.name in MANIFESTS:
            manifests.append(rel)
        if rel.suffix.lower() in CODE_SUFFIXES:
            code.append(rel)
        elif _license_file_name(rel):
            legal.append(rel)

    legal_scopes = _scopes(root, legal, "license_file", _license_file)
    manifest_scopes = _scopes(root, manifests, "manifest", _declared)
    resolved = {}
    for rel in code:
        own, own_notices = _header(root / rel, rel)
        license_file = _nearest(rel, legal_scopes)
        resolution = _resolve(own, license_file, _nearest(rel, manifest_scopes))
        notices = own_notices or (license_file.notices if license_file else ())
        resolved[rel.as_posix()] = replace(resolution, notices=notices)
    return resolved


def permissive(expression: str | None) -> bool:
    """Whether code under this expression can be copied keeping only notices: every license an
    AND requires is permissive or public domain, or at least one choice of an OR is."""
    return bool(expression) and _permissive(licensing().parse(expression))


def shareable(expression: str | None) -> bool:
    """Whether an expression lets the code be shared: every license an AND requires does, or at
    least one choice of an OR. Code under anything else (proprietary, source-available, unknown,
    or no license found) is linked to, not shown."""
    return bool(expression) and _shareable(licensing().parse(expression))


def choices(expression: str) -> list[tuple[str, ...]]:
    """The ways to comply with an expression, each the licenses it takes together:
    `MIT OR (Apache-2.0 AND BSD-3-Clause)` is [("MIT",), ("Apache-2.0", "BSD-3-Clause")]."""
    dnf = licensing().dnf(licensing().parse(expression))
    alternatives = dnf.args if isinstance(dnf, licensing().OR) else (dnf,)
    return [
        tuple(sorted(str(a) for a in (alt.args if isinstance(alt, licensing().AND) else (alt,))))
        for alt in alternatives
    ]


def _permissive(node: Any) -> bool:
    if isinstance(node, licensing().AND):
        return all(_permissive(arg) for arg in node.args)
    if isinstance(node, licensing().OR):
        return any(_permissive(arg) for arg in node.args)
    if isinstance(node, LicenseWithExceptionSymbol):
        node = node.license_symbol
    return _categories().get(node.key.lower()) in PERMISSIVE_CATEGORIES


def _shareable(node: Any) -> bool:
    if isinstance(node, licensing().AND):
        asked = [arg for arg in node.args if str(arg).lower() not in _harmless()]
        return bool(asked) and all(_shareable(arg) for arg in asked)
    if isinstance(node, licensing().OR):
        return any(_shareable(arg) for arg in node.args)
    if isinstance(node, LicenseWithExceptionSymbol):
        node = node.license_symbol
    return _categories().get(node.key.lower()) in SHAREABLE_CATEGORIES


@cache
def _harmless() -> frozenset[str]:
    """What ScanCode names beside a license that asks for nothing more: a disclaimer of warranty,
    a grant of patents, an exception to a copyleft license."""
    return frozenset(
        key.lower()
        for lic in get_licenses_db().values()
        if (lic.is_exception and lic.category == "Unstated License")
        or lic.category == "Patent License"
        or lic.key == "warranty-disclaimer"
        for key in (f"licenseref-scancode-{lic.key}", *lic.spdx_keys())
    )


@cache
def _categories() -> dict[str, str]:
    """ScanCode LicenseDB category by SPDX id (and its other ids), lower-cased."""
    categories = {}
    for lic in get_licenses_db().values():
        categories[f"licenseref-scancode-{lic.key}"] = lic.category
        for key in lic.spdx_keys():
            categories[key.lower()] = lic.category
    return categories


def _combine(expressions: Iterable[str]) -> str | None:
    """AND of the distinct terms of the expressions, flattened (`MIT AND (MIT AND Apache-2.0)` is
    `MIT AND Apache-2.0`), leaving out pointers and contributor agreements."""
    terms: dict[str, Any] = {}

    def add(node: Any) -> None:
        if isinstance(node, licensing().AND):
            for arg in node.args:
                add(arg)
        elif not _pointer_or_cla(node):
            terms.setdefault(str(node), node)

    for expression in expressions:
        if expression:
            add(licensing().parse(expression))
    if len(terms) < 2:
        return next(iter(terms), None)
    return str(licensing().AND(*terms.values()))


def _pointer_or_cla(node: Any) -> bool:
    """A pointer to another file ("see LICENSE"), or a contributor agreement ("by contributing
    you release your content..."): neither is the license of the code."""
    key = str(node).lower()
    return "unknown-license-reference" in key or _categories().get(key) == "CLA"


Lines = tuple[tuple[int, int], ...]


class _Detected(NamedTuple):
    expression: str | None
    texts: Lines  # matched as the whole text of a license
    matched: dict[int, tuple[bool, ...]]  # by line, which of its words are those of a license


@lru_cache(maxsize=1 << 16)
def _detect(text: str, approximate: bool = True) -> _Detected:
    """What ScanCode detects in a text, and the words it matched.
    Headers repeat across a project's files, and license texts across projects, so each distinct
    text is matched once per process. Without `approximate`, only exact matches of license
    texts, notices and SPDX ids."""
    # Below 50 are fragments of longer notices: 12% of an EUPL notice matched in an MIT header.
    found = get_licenses(
        None,
        query_string=text,
        min_score=50,
        approximate=approximate,
        include_text=True,
        license_text_diagnostics=True,
    )
    return _detected(text, found["license_detections"])


def _detected(text: str, detections: list[dict[str, Any]]) -> _Detected:
    matches = [m for d in detections for m in d["matches"]]
    lines = text.splitlines()
    matched: dict[int, tuple[bool, ...]] = {}
    for m in matches:
        if not _combine([m["license_expression_spdx"]]):
            continue  # a pointer
        for n, line in enumerate(m["matched_text_diagnostics"].splitlines(), m["start_line"]):
            words = len(re.findall(r"\w+", lines[n - 1])) if n <= len(lines) else 0
            # A match goes from its first word to its last, over any clause put in between, whose
            # words ScanCode puts in brackets.
            own = [w[0] != "\0" for w in re.findall(r"\0?\w+", _BRACKETS.sub(_marked, line))]
            before = max(words - len(own), 0) if n == m["start_line"] else 0
            flags = ([False] * before + own + [False] * words)[:words]
            known = matched.get(n, (False,) * words)
            matched[n] = tuple(map(or_, known, flags, strict=True))
    return _Detected(
        _combine(d["license_expression_spdx"] for d in detections),
        tuple(
            (m["start_line"], m["end_line"])
            for m in matches
            if m["rule_identifier"] in _license_texts()
        ),
        matched,
    )


_BRACKETS = re.compile(r"\[([^\[\]\s]+)\]")


def _marked(bracketed: re.Match[str]) -> str:
    return re.sub(r"\w+", lambda word: f"\0{word[0]}", bracketed[1])


@cache
def _license_texts() -> frozenset[str]:
    """ScanCode rules that are the whole text of a license: its canonical `*.LICENSE` and the
    variants a project's copy matches instead (`gpl-2.0_temple_variant.RULE`, the old address)."""
    return frozenset(r.identifier for r in get_index().rules_by_rid if r.is_license_text)


@lru_cache(maxsize=1 << 16)
def _copyrights(text: str, license_texts: Lines = ()) -> tuple[str, ...]:
    """The copyright statements in a text, without email addresses. Those inside the text of a
    license are the license's own, like the FSF's in a copy of the GPL, and are left out."""
    lines = list(enumerate(text.splitlines(), 1))
    found = detect_copyrights_from_lines(lines, include_holders=False, include_authors=False)
    return tuple(
        dict.fromkeys(
            " ".join(without_emails(d.copyright).split())
            for d in found
            if not any(a <= d.start_line and d.end_line <= b for a, b in license_texts)
        )
    )


def _header(path: Path, rel: PurePosixPath) -> tuple[Evidence | None, tuple[str, ...]]:
    """The license a file's header names, and its copyright statements."""
    if path.stat().st_size > _MAX_SCAN:
        return None, ()
    text = read_text(path)
    header = "\n".join(text.splitlines()[: header_end(text, rel.suffix.lower())])
    if not _HINT.search(header):
        return None, ()
    # Approximate matching costs ~0.5 s a header with prose beside its notice; it is kept for
    # notices that no exact match finds, edited ones.
    found = _detect(header, approximate=False)
    if not found.expression:
        found = _detect(header)
    own = Evidence("header", rel.as_posix(), found.expression) if found.expression else None
    return own, _copyrights(header, found.texts)


def _license_file(path: Path) -> _Read:
    if path.stat().st_size > _MAX_SCAN:
        return _Read(None)
    return _license_text(read_text(path))


@lru_cache(maxsize=1 << 16)
def _license_text(text: str) -> _Read:
    reserved, terms, rest = _reserved(text)
    found = _detect(rest)
    if reserved and found.expression and not permissive(found.expression):
        reserved, terms, rest, found = (), (), text, _detect(text)
    expression = found.expression
    if (not expression or permissive(expression)) and _adds_terms(rest, found):
        # Conditions added to a permissive license ("a modified version of the Apache License"),
        # or terms of its own.
        expression = _combine([expression or UNKNOWN, UNKNOWN])
    if reserved and not expression:
        expression = UNKNOWN  # so that what it sets apart is not lost with it
    return _Read(expression, _copyrights(rest, found.texts), reserved, terms)


def _adds_terms(text: str, found: _Detected) -> bool:
    """Whether a license file has terms that the licenses recognized in it do not."""
    left = []
    words: list[str] = []
    known: list[bool] = []
    for n, line in enumerate(text.splitlines(), 1):
        own = re.findall(r"\w+", line)
        flags = found.matched.get(n, (False,) * len(own))
        words += own
        known += flags
        if 2 * sum(flags) < len(flags) and not _COPYRIGHT.search(line):
            left.append(line.strip())
    unmatched = " ".join(left)
    if len(_WORD.findall(unmatched)) > _MAX_LEFT and _CONDITION.search(unmatched):
        return True
    flat = " ".join(words)
    for m in _PROHIBITION.finditer(flat):
        first = flat.count(" ", 0, m.start())
        said = known[first : first + m[0].count(" ") + 1]
        if 2 * sum(said) < len(said):
            return True
    return False


def _reserved(text: str) -> tuple[tuple[str, ...], tuple[str, ...], str]:
    """The directories a license file puts under other terms (`All content that resides under the
    "ee/" directory is licensed under the license defined in "ee/LICENSE"`), the files those terms
    are in, and the rest of it."""
    reserved: list[str] = []
    terms: list[str] = []
    rest = []
    below = False  # in the terms of those directories, given in the file itself
    for block in _BLOCK.split(text):
        if below and not _REMAINDER.search(block):
            continue
        below = False
        directories: list[str] = []
        if _OTHER_TERMS.search(block) and not _OUTSIDE.search(block):
            named = _DIRECTORY.findall(_URL.sub(r" \1 ", block))
            paths = ("".join(groups).split("*")[0].strip("/") for groups in named)
            for path in filter(None, paths):
                license_file = "licen" in PurePosixPath(path).name.lower()
                (terms if license_file else directories).append(path)
        reserved.extend(directories)
        if directories:
            # What it forbids in a sentence that names none of them is said of everything.
            sentences = re.split(r"(?<=[.;。])\s+", " ".join(block.split()))
            rest += [
                sentence
                for sentence in sentences
                if _PROHIBITION.search(" ".join(re.findall(r"\w+", sentence)))
                and not any(
                    re.search(rf"(?<!\w){re.escape(d)}(?!\w)", sentence) for d in directories
                )
            ]
            below = "defined below" in block and bool(_REMAINDER.search(text))
        elif not _TEMPLATE.match(block):
            rest.append(block)
    if not reserved:
        return (), (), text
    return tuple(dict.fromkeys(reserved)), tuple(dict.fromkeys(terms)), "\n\n".join(rest)


def _declared(path: Path) -> _Read:
    return _Read(_declared_expression(path))


def _declared_expression(path: Path) -> str | None:
    """The license a manifest declares. An SPDX expression in the field made for one (PEP 639
    `project.license`, `License-Expression`) is taken as written: ScanCode would AND it with the
    classifiers, turning `MIT OR Apache-2.0` into `(MIT OR Apache-2.0) AND MIT`."""
    explicit = None
    text = read_text(path)
    if path.name == "pyproject.toml":
        with contextlib.suppress(tomllib.TOMLDecodeError):
            explicit = tomllib.loads(text).get("project", {}).get("license")
    elif path.name == "PKG-INFO":
        explicit = email.parser.Parser().parsestr(text, headersonly=True).get("License-Expression")
    if isinstance(explicit, str):
        valid = licensing().validate(explicit)
        if not valid.errors:
            return str(valid.normalized_expression)
    try:
        packages = get_package_data(str(path))["package_data"]
    except Exception:  # ScanCode's manifest parsers raise anything on malformed input
        return None
    return _combine(p["declared_license_expression_spdx"] for p in packages)


def _scopes(
    root: Path,
    files: list[PurePosixPath],
    kind: str,
    read: Callable[[Path], _Read],
) -> dict[PurePosixPath, _Scope]:
    """One scope per directory: the AND of what its files name, with each file as evidence, and
    their copyright statements."""
    found: dict[PurePosixPath, list[tuple[Evidence, _Read]]] = {}
    for rel in files:
        said = read(root / rel)
        if said.expression:
            evidence = Evidence(kind, rel.as_posix(), said.expression)
            found.setdefault(rel.parent, []).append((evidence, said))
    scopes = {}
    for directory, sources in found.items():
        reserved = [name for _, said in sources for name in said.reserved]
        terms = [name for _, said in sources for name in said.terms]
        expressions = []
        for evidence, said in sources:
            # LICENSE_PROPRIETARY beside the LICENSE: the terms of the directories set apart, when
            # one of the two says so, or their names do. Anything else is said of everything.
            name = PurePosixPath(evidence.path).name
            after = re.split(r"[._-]", name, maxsplit=1)[-1].lower().removesuffix(".md")
            apart = bool(said.reserved) or after in {d.lower() for d in reserved}
            apart = apart or name.partition(".")[0] in {t.partition(".")[0] for t in terms}
            if reserved and apart and not shareable(said.expression):
                terms.append(name)
                if after != name.lower():
                    reserved.append(after)
            else:
                expressions.append(evidence.expression)
        expression = _combine(expressions or [e.expression for e, _ in sources])
        if expression:
            depth = 0 if directory == PurePosixPath(".") else len(directory.parts)
            scopes[directory] = _Scope(
                depth,
                expression,
                tuple(evidence for evidence, _ in sources),
                tuple(dict.fromkeys(n for _, said in sources for n in said.notices)),
                tuple(dict.fromkeys(reserved)),
                tuple(dict.fromkeys(terms)),
            )
    return scopes


def _nearest(rel: PurePosixPath, scopes: dict[PurePosixPath, _Scope]) -> _Scope | None:
    """The scope of the nearest directory around a file that has one. In a directory that any of
    them reserves, a permissive license is not taken for the whole of it, unless it came with
    another project's code."""
    around = [p for p in rel.parents if p in scopes]
    if not around:
        return None
    nearest = scopes[around[0]]
    for directory in around:
        if VENDORED_DIRS.intersection(around[0].relative_to(directory).parts):
            break
        scope = scopes[directory]
        below = f"/{rel.relative_to(directory).as_posix()}/"
        name = next((name for name in scope.reserved if f"/{name}/" in below), None)
        if name is None:
            continue
        apart = directory / (below[1 : below.index(f"/{name}/") + 1] + name)
        wanted = {(directory / t).as_posix() for t in scope.terms}
        evidence = [
            Evidence("reserved_directory", apart.as_posix(), UNKNOWN),
            *(e for s in scopes.values() for e in s.evidence if e.path in wanted),
        ]
        said = (*nearest.evidence, *(scope.evidence if scope is not nearest else ()), *evidence)
        expression: str | None = nearest.expression
        if scope is nearest:
            expression = UNKNOWN
        elif permissive(expression):
            expression = _combine([nearest.expression, UNKNOWN])
        return replace(
            nearest, expression=expression or UNKNOWN, evidence=tuple(dict.fromkeys(said))
        )
    return nearest


def _resolve(
    own: Evidence | None, license_file: _Scope | None, manifest: _Scope | None
) -> Resolution:
    scopes = [s for s in (license_file, manifest) if s is not None]
    evidence = tuple(e for s in scopes for e in s.evidence)
    apart = any(e.kind == "reserved_directory" for e in evidence)
    if own is not None:
        conflict = any(not _same(own.expression, s.expression) for s in scopes)
        if apart and permissive(own.expression):
            both = _combine([own.expression, UNKNOWN])
            return Resolution(both, "C", (own, *evidence), True)
        return Resolution(own.expression, "A", (own, *evidence), conflict)
    if license_file is not None and manifest is not None:
        if licensing().is_equivalent(license_file.expression, manifest.expression):
            return Resolution(license_file.expression, "B", evidence, False)
        if _same(license_file.expression, manifest.expression):
            # LICENSE-MIT and LICENSE-APACHE beside `MIT OR Apache-2.0`, or COPYING beside
            # `LGPL-2.1-or-later`: only the manifest can say how the licenses combine, or that a
            # later version may be chosen.
            return Resolution(manifest.expression, "B", evidence, False)
        if license_file.depth <= manifest.depth and _unclear(license_file, manifest):
            both = _combine([manifest.expression, license_file.expression])
            return Resolution(both, "C", evidence, True)
        winner = manifest if manifest.depth > license_file.depth else license_file
        return Resolution(winner.expression, "C", evidence, True)
    if scopes:
        return Resolution(scopes[0].expression, "C", evidence, apart)
    return Resolution(None, "X", (), False)


def _unclear(license_file: _Scope, manifest: _Scope) -> bool:
    """Whether the one that would win is permissive only because the other is not heard."""
    if manifest.depth == license_file.depth:
        # Words of a manifest that name no license (`UNLICENSED`, "see LICENSE") say nothing
        # against the license file beside it.
        against = _of(manifest.expression) - PERMISSIVE_CATEGORIES - {"Unstated License"}
        return (
            permissive(license_file.expression)
            and not permissive(manifest.expression)
            and bool(against)
        )
    if not permissive(manifest.expression) or permissive(license_file.expression):
        return False
    below = PurePosixPath(manifest.evidence[0].path).parts[license_file.depth :]
    if VENDORED_DIRS.intersection(below):
        return False  # another project's package, under the license it came with
    # A repository of several free licenses, each with its text at the root, whose packages say
    # which is theirs.
    around = set(licensing().license_keys(license_file.expression))
    vouched = around.issuperset(licensing().license_keys(manifest.expression))
    free = _of(license_file.expression) <= SHAREABLE_CATEGORIES | {"Unstated License"}
    return not (vouched and free and UNKNOWN not in around)


def _of(expression: str) -> set[str | None]:
    """The categories of the licenses in an expression."""
    return {_categories().get(key.lower()) for key in licensing().license_keys(expression)}


def _same(a: str, b: str) -> bool:
    """Whether two expressions name the same licenses, however combined. `-only` and `-or-later`
    count as the same: a GNU license text never says "or later", only a notice or a manifest
    does."""

    def keys(expression: str) -> set[str]:
        return {_GNU_VERSION.sub("", key) for key in licensing().license_keys(expression)}

    return keys(a) == keys(b)
