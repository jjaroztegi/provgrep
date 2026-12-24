"""Search the index: the one query engine behind the command line, the HTTP API and the MCP
server.

Lexical search over each snippet's name, comments and docstrings, code and path. Identifiers are
split into words (`parseRtpHeader` and `parse_rtp_header` give parse, rtp, header) and a joined
identifier is kept whole as well, then English stemming; BM25 ranks, with a weight per field.
Filters (language, licenses, level) are part of the query, so they act before ranking.

With embeddings of the code (dense.py), the first RERANK results are then ordered by meaning:
how close each one's code is to the query.

tantivy-py scores every document a query matches (it collects without block-max pruning), so the
time a search takes is the number of documents it scores. Two things keep that down: a document
must have one of the query's rarer terms (common ones only add to the score of those), and the
index is cut into partitions searched at once, each a sample of the whole so their scores
compare (build.py).

Code is returned with its license, evidence and notices, and not at all when no license was
found: that rule is applied here, once, for every interface. Asked for a project's license, a
search keeps the code OSADL's matrix says may go into it, and says why (compatibility.py).
"""

import itertools
import json
import mmap
import os
import re
import sqlite3
import struct
import threading
from collections.abc import Iterable, Sequence
from compression import zstd
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import quote

import numpy as np
import tantivy
from tantivy import Occur, Query

from provgrep import compatibility, corrections, dense
from provgrep.compatibility import Verdict

FIELDS = {"symbol": 2.0, "doc": 2.0, "path": 1.0, "code": 1.0}
IDENTIFIER = 3.0
LEVELS = ("A", "B", "C", "X")
# Each combination of the licenses in an allow list is one term of the query.
MAX_ALLOWED = 8
MAX_QUERY = 1000  # characters: a question, not a file
MAX_REQUIRED = 8
ID_LENGTH = 16  # hex digits of a snippet's hash that name it
MAX_COPIES = 1000  # listed at most for a snippet: one has 3,069, all in one repository
HASH_BYTES = 16  # of a code's sha256, kept to tell functions apart
# Functions whose code is compressed together, by id: 16% smaller than one by one, and read in
# 40 us. Ids are the order functions were first found in, so a block's are much alike.
BLOCK = 16
BUCKETS = 256  # by the first byte of the hash: a partition is a run of them
# A term in more than this share of a field's documents does not make a document match on its
# own, as in Lucene's common terms query. At 0.01 the intent suites rank as well as with no cut,
# and a search scores a third of the documents.
COMMON = 0.01
RERANK = 100  # lexical results ordered by meaning, when the index has embeddings
SQLITE_CACHE_KB = 64  # each database's own cache of its pages (see _open)
# en_stem as tantivy defines it: the tokens the text fields hold.
_ANALYZER = (
    tantivy.TextAnalyzerBuilder(tantivy.Tokenizer.simple())
    .filter(tantivy.Filter.remove_long(40))
    .filter(tantivy.Filter.lowercase())
    .filter(tantivy.Filter.stemmer("english"))
    .build()
)
_WORD = re.compile(r"\w+")
_ASCII_PARTS = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")
_STOP = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "do",
        "does",
        "for",
        "from",
        "how",
        "i",
        "in",
        "into",
        "is",
        "it",
        "its",
        "me",
        "my",
        "of",
        "on",
        "or",
        "so",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "this",
        "to",
        "use",
        "using",
        "via",
        "what",
        "when",
        "where",
        "which",
        "with",
        "without",
    ]
)


def terms(text: str) -> list[str]:
    """Lower-cased words: each identifier whole without its underscores, the prefixes that name
    its family, then its parts, split at `_`, case changes and digits (`XRenderFillRectangle`:
    xrenderfillrectangle, xrender, xrenderfill, x, render, fill, rectangle; `parse_rtp_header`:
    parsertpheader, parsertp, parse, rtp, header). A family is how APIs are named and asked
    for: XRender*, XShm*, epoll_*."""
    out = []
    for word in _WORD.findall(text):
        parts = _parts(word)
        if len(parts) < 2:
            out += parts
        else:
            prefixes = ["".join(parts[:n]) for n in range(2, len(parts))]
            out += ["".join(parts), *prefixes, *parts]
    return out


def licenses_of(text: str | None, project: str | None = None) -> str | list[str]:
    """The licenses filter as people write it: "permissive", "any", or SPDX ids, comma-separated.
    Unsaid, it is permissive, or any when the project's license already filters."""
    if not text:
        return "any" if project else "permissive"
    word = text.strip().lower()
    return word if word in ("permissive", "any") else text.split(",")


def identifiers(text: str) -> set[str]:
    """Every identifier in a text, whole, as terms() keeps it: lower-cased and without
    underscores (`parse_rtp_header` and `parseRtpHeader` are both parsertpheader)."""
    return {"".join(parts) for word in _WORD.findall(text) if (parts := _parts(word))}


def _parts(word: str) -> list[str]:
    if word.isascii():
        return [part.lower() for part in _ASCII_PARTS.findall(word)]
    return [part for chunk in word.split("_") if chunk for part in _split(chunk)]


def query_terms(query: str) -> list[str]:
    """The terms of a query as the query parser takes them. An identifier typed as one
    (`XRender`, `epoll_wait`) weighs IDENTIFIER times a word: whoever types it knows the name.
    A name and a number (`X11`, `SDL2`) is a word: the code that calls Xlib does not say X11,
    and weighed as an identifier it brought the functions named after it first. The single
    letters an identifier splits into (`XRender`: x) are left out; most code has them. So are
    words like `the` and `to` (_STOP), unless the query has nothing else: each is in a fifth to a
    third of all functions, and every result was moved along their postings in four fields.
    """
    out = []
    for word in _WORD.findall(query):
        if word.lower() in _STOP:
            continue
        found = terms(word)
        parts = _parts(word)
        numbered = len(parts) == 2 and parts[1].isdigit() and not parts[0].isdigit()
        if len(found) > 1 and not numbered:
            out.append(f"{found[0]}^{IDENTIFIER}")
            found = found[1:]
        out += [t for t in found if len(t) > 1]
    return out or terms(query)


def _split(word: str) -> list[str]:
    """_ASCII_PARTS for any script: at a lower-to-upper change, between digits and the rest, and
    before the last capital of a run followed by a lower-case letter (HTTPServer: HTTP, Server)."""
    parts = []
    start = 0
    for i in range(1, len(word)):
        a, b = word[i - 1], word[i]
        after = word[i + 1] if i + 1 < len(word) else ""
        if (
            (a.islower() and b.isupper())
            or (a.isdigit() != b.isdigit())
            or (a.isupper() and b.isupper() and after.islower())
        ):
            parts.append(word[start:i].lower())
            start = i
    parts.append(word[start:].lower())
    return parts


@dataclass(frozen=True)
class License:
    expression: str | None  # SPDX; None when no license was found
    choices: list[list[str]]  # the ways to comply with it, each the licenses it takes together
    permissive: bool  # whether a permissive filter lets it through (licenses.permissive)
    shareable: bool  # whether it lets the code be shown (licenses.shareable)
    level: str
    conflict: bool
    evidence: list[dict[str, str]]
    notices: list[str]  # copyright statements


@dataclass(frozen=True)
class Location:
    repo: str
    commit: str
    stars: int
    path: str
    start: int
    end: int
    symbol: str
    vendored: bool
    url: str  # the lines at the pinned commit
    license: License


@dataclass(frozen=True)
class Result:
    id: str
    score: float  # the cosine of its code with the query among the first RERANK, else BM25
    language: str
    code: str | None  # None when no license was found: link only
    location: Location  # where the code shown is from
    copies: int  # locations of the same code in the corpus
    repos: int
    licenses: int  # distinct licenses among the copies
    compatibility: Verdict | None = None  # with the project's license the search was asked for


@dataclass(frozen=True)
class Page:
    total: int
    results: list[Result]


@dataclass(frozen=True)
class Snippet:
    result: Result
    copies: list[Location]


class Index:
    """An index directory, opened read-only."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
        self.partitions = len(list((path / "partitions").iterdir()))
        self._dbs = [
            _open(path / "partitions" / str(n) / "records.sqlite") for n in range(self.partitions)
        ]
        # Partitions name files by their id in sources, read through one connection of its own:
        # attached to each partition's, it was opened, and cached, once per partition.
        self._sources = _open(path / "sources.sqlite")
        self._texts = _has_table(self._sources, "texts")  # deduplicated JSON (build.py)
        # A connection runs one statement at a time: two threads with the same query share its
        # prepared statement, and one's rows went missing from the other's (500s under load).
        self._locks = [threading.Lock() for _ in range(self.partitions)]
        self._sources_lock = threading.Lock()
        self._code = [Code(path, n) for n in range(self.partitions)]
        self._searchers = [
            tantivy.Index.open(str(path / "partitions" / str(n) / "lexical")).searcher()
            for n in range(self.partitions)
        ]
        random_reads(path)  # before _firsts reads documents: their pages, not the 31 around
        # A partition's segments hold its snippets in id order (build.py): a document's snippet is
        # its segment's first one plus its address there, with no read of the document.
        self._firsts = [_firsts(n, s) for n, s in enumerate(self._searchers)]
        self._schema = schema()
        self._corrections, corrected = corrections.load(path)
        self._corrected = self._where_corrected()
        found = sum(
            s.search(q, 1).count  # type: ignore[attr-defined]  # not in its stubs
            for s in self._searchers
            for q in self._corrected.values()
        )
        if found != corrected:
            raise ValueError(f"corrections.json is for {corrected} functions, not {found}")
        self._documents = sum(searcher.num_docs for searcher in self._searchers)
        # Documents with a term, by field and term: each count is a lookup in every partition's
        # term dictionary, and a query is typed a word at a time, each search the words before.
        # A closure over the searchers, not a bound method: that would make a cycle, and the
        # index (its maps, which Windows will not let a file be replaced under) outlive its use.
        searchers = self._searchers
        self._doc_freq = lru_cache(maxsize=1 << 16)(
            lambda field, token: sum(s.doc_freq(field, token) for s in searchers)
        )
        self._pool = ThreadPoolExecutor(self.partitions)  # tantivy-py releases the GIL
        self._compatible: dict[str, list[str]] = {}  # license terms, by project license
        self.vectors = None
        if (path / "dense.json").exists():
            self.vectors = dense.Vectors(path, self.manifest["built"], self.partitions)
            # A query asked again (another filter, the next page) is not embedded again
            self._meaning = lru_cache(maxsize=1024)(dense.Encoder(queries=True).query)
            random_reads(path)  # and the vectors' map

    def search(
        self,
        query: str,
        *,
        languages: Sequence[str] = (),
        licenses: str | Sequence[str] = "permissive",
        project: str | None = None,
        levels: Sequence[str] = (),
        require: Sequence[str] = (),
        limit: int = 10,
        offset: int = 0,
    ) -> Page:
        """Snippets for a query, best first. licenses: "permissive", "any", or the SPDX ids
        allowed (a snippet passes if one way to comply with its license needs only those).
        project: the license of the project the code is for; only code OSADL's matrix says may
        go into it passes, each result with the verdict. require: identifiers the code must
        contain, whole; `A|B` for either."""
        if limit < 1 or offset < 0:
            raise ValueError("limit must be at least 1 and offset at least 0")
        if len(query) > MAX_QUERY:
            raise ValueError(f"a query has at most {MAX_QUERY} characters, not {len(query)}")
        if len(require) > MAX_REQUIRED:
            raise ValueError(f"require at most {MAX_REQUIRED} identifiers, not {len(require)}")
        languages = [language.lower() for language in languages]
        if project is not None:
            project = compatibility.project(project)
        clauses = []
        text = self._text(query_terms(query))
        if text is not None:
            clauses.append((Occur.Must, text))
        filters = []
        for identifier in require:
            # An alternative of several names (`io.open`, Lisp's `with-open-file`) needs them all.
            alternatives = [sorted(w) for alt in identifier.split("|") if (w := identifiers(alt))]
            if not alternatives:
                raise ValueError(f"not an identifier: {identifier!r}")
            filters.append(
                Query.boolean_query(
                    [(Occur.Should, self._all("identifiers", words)) for words in alternatives]
                )
            )
        if text is None and not filters:
            return Page(0, [])
        if languages:
            filters.append(self._any("language", languages))
        if licenses == "permissive":
            filters.append(Query.term_query(self._schema, "permissive", 1))
        elif licenses != "any":
            allowed = sorted({spdx.strip().lower() for spdx in licenses if spdx.strip()})
            if not 0 < len(allowed) <= MAX_ALLOWED:
                raise ValueError(f"allow 1 to {MAX_ALLOWED} licenses, not {len(allowed)}")
            combinations = [
                " + ".join(c)
                for n in range(1, len(allowed) + 1)
                for c in itertools.combinations(allowed, n)
            ]
            filters.append(self._any("license", combinations))
        if project is not None:
            fits = self._fits(project)
            filters.append(Query.term_set_query(self._schema, "license", fits))
        # What corrections.py puts right passes no license filter, and is at another level than the
        # index says.
        wrong = list(self._corrected.values())
        if levels:
            filters.append(self._any("level", levels))
            if licenses == "any" and project is None:
                right = [q for level, q in self._corrected.items() if level in levels]
                wrong = [q for level, q in self._corrected.items() if level not in levels]
                filters[-1] = Query.boolean_query(
                    [(Occur.Should, q) for q in (filters[-1], *right)]
                )
        elif licenses == "any" and project is None:
            wrong = []
        clauses += [(Occur.MustNot, q) for q in wrong]
        clauses += [(Occur.Must, Query.const_score_query(f, 0.0)) for f in filters]
        combined = Query.boolean_query(clauses)
        vectors = self.vectors if text is not None else None  # nothing to order by without words
        depth = max(offset + limit, RERANK) if vectors is not None else offset + limit
        searches = [self._pool.submit(s.search, combined, depth) for s in self._searchers]
        # The query is embedded while the shards are searched: it needs none of their results.
        meaning = self._meaning(query) if vectors is not None else None
        found = [future.result() for future in searches]
        hits = sorted(
            ((score, n, address) for n, part in enumerate(found) for score, address in part.hits),
            key=lambda hit: -hit[0],
        )[:depth]
        # A snippet is (partition, its id there).
        ranked = [
            (score, (n, self._firsts[n][address.segment_ord] + address.doc))
            for score, n, address in hits
        ]
        if vectors is not None:
            head = [snippet for _, snippet in ranked[:RERANK]]
            cosines = vectors.similarity(meaning, head)
            ranked = sorted(zip(cosines, head, strict=True), key=lambda h: -h[0]) + ranked[RERANK:]
        ranked = ranked[offset : offset + limit]
        rows = self._rows([snippet for _, snippet in ranked])
        total = sum(part.count for part in found)  # type: ignore[attr-defined]  # not in its stubs
        return Page(total, [_result(rows[snippet], score, project) for score, snippet in ranked])

    def snippet(self, id: str, copies: int = MAX_COPIES) -> Snippet | None:
        """A snippet by its id, with the first `copies` locations of its code (at most
        MAX_COPIES); its result's `copies` counts them all."""
        found = self._find(id)
        if found is None:
            return None
        n, snippet = found
        listed = self._read(
            n,
            "SELECT file, start, end, symbol FROM locations WHERE snippet = ? ORDER BY id LIMIT ?",
            (snippet, max(0, min(copies, MAX_COPIES))),
        )
        files = self._files({row[0] for row in listed})
        result = _result(self._rows([found])[found], 0.0)
        return Snippet(result, [_location(files[f], *rest) for f, *rest in listed])

    def code_of(self, id: str) -> str | None:
        """A snippet's code whatever its license: to measure search with, never to show."""
        found = self._find(id)
        if found is None:
            return None
        n, snippet = found
        return self._code[n]([snippet])[snippet]

    def _find(self, id: str) -> tuple[int, int] | None:
        """The partition a snippet id is in, and its id there."""
        if len(id) != ID_LENGTH or not all(c in "0123456789abcdef" for c in id):
            return None
        n = partition(int(id[:2], 16), self.partitions)
        low = bytes.fromhex(id)
        high = (int(id, 16) + 1).to_bytes(ID_LENGTH // 2) if id != "f" * ID_LENGTH else b"\xff" * 9
        rows = self._read(n, "SELECT id FROM snippets WHERE hash >= ? AND hash < ?", (low, high))
        return (n, rows[0][0]) if rows else None

    def _text(self, words: list[str]) -> Query | None:
        """The words in every field, weighted; a document must have one of the rarer ones (see
        COMMON), unless they are all common."""
        rare: list[tuple[Occur, Query]] = []
        common: list[tuple[Occur, Query]] = []
        for word in words:
            term, _, weight = word.partition("^")
            for token in _ANALYZER.analyze(term):
                for field, boost in FIELDS.items():
                    documents = self._doc_freq(field, token)
                    if not documents:
                        continue
                    found = Query.term_query(self._schema, field, token, index_option="freq")
                    clause = (Occur.Should, Query.boost_query(found, boost * float(weight or 1)))
                    (common if documents > COMMON * self._documents else rare).append(clause)
        if not rare or not common:
            return Query.boolean_query(rare or common) if rare or common else None
        return Query.boolean_query(
            [(Occur.Must, Query.boolean_query(rare)), (Occur.Should, Query.boolean_query(common))]
        )

    def _fits(self, project: str) -> list[str]:
        """The license terms in the index (a way to comply, its SPDX ids lower-cased, joined by
        " + ") whose verdict for the project is yes."""
        if project not in self._compatible:
            indexed = {t for s in self._searchers for t, _ in s.terms_with_prefix("license", "")}
            self._compatible[project] = sorted(
                term
                for term in indexed
                if compatibility.verdict(project, [term.split(" + ")]).answer == "yes"
            )
        return self._compatible[project]

    def _all(self, field: str, values: Sequence[str]) -> Query:
        return Query.boolean_query(
            [(Occur.Must, Query.term_query(self._schema, field, v)) for v in values]
        )

    def _any(self, field: str, values: Sequence[str]) -> Query:
        return Query.boolean_query(
            [(Occur.Should, Query.term_query(self._schema, field, v)) for v in values]
        )

    def _read(self, n: int, sql: str, parameters: Sequence[Any]) -> list[Any]:
        """The rows of a query of partition n's records."""
        with self._locks[n]:
            return self._dbs[n].execute(sql, parameters).fetchall()

    def _files(self, ids: set[int]) -> dict[int, tuple[Any, ...]]:
        """The rows of files in sources, by id, with their repository's."""
        texts = (
            "c.json, f.permissive, f.shareable, f.level, f.conflict, e.json, n.json FROM files f"
            " JOIN texts c ON c.id = f.choices JOIN texts e ON e.id = f.evidence"
            " JOIN texts n ON n.id = f.notices"
            if self._texts
            else "f.choices, f.permissive, f.shareable, f.level, f.conflict, f.evidence, f.notices"
            " FROM files f"
        )
        listed = sorted(ids)
        with self._sources_lock:
            rows = self._sources.execute(
                f"SELECT f.id, r.name, r.commit_id, r.stars, f.path, f.vendored, f.license, {texts}"
                f" JOIN repos r ON r.id = f.repo WHERE f.id IN ({','.join('?' * len(listed))})",
                listed,
            ).fetchall()
        return {row[0]: self._put_right((*row[1:], self._texts)) for row in rows}

    def _put_right(self, file: tuple[Any, ...]) -> tuple[Any, ...]:
        """A file's row with its license as corrections.py has it."""
        repo, _, _, path, _, expression, _, _, _, level = file[:10]
        c = self._correction(repo, path, expression, level)
        if c is None:
            return file
        kept = [e for e in json.loads(file[11]) if e["kind"] != "license_file"]
        first = [e for e in kept if e["kind"] == "header"]
        evidence = [*first, *c.evidence, *(e for e in kept if e not in first)]
        license = (c.expression, json.dumps(c.choices), 0, c.shareable, c.level, c.conflict)
        notices = file[12] if c.notices is None else json.dumps(c.notices)
        return (*file[:5], *license, json.dumps(evidence), notices, *file[13:])

    def _correction(
        self, repo: str, path: str, expression: str | None, level: str
    ) -> corrections.Correction | None:
        return next(
            (c for c in self._corrections.get(repo, ()) if c.covers(path, expression, level)), None
        )

    def _where_corrected(self) -> dict[str, Query]:
        """The documents that corrections.py puts right, by the level it puts them at. They are
        found by words of their path, so a few others with the same license are too."""
        found: dict[str, dict[str, set[tuple[tuple[str, ...], tuple[str, ...]]]]] = {}
        for c in itertools.chain.from_iterable(self._corrections.values()):
            stored = found.setdefault(c.level, {}).setdefault(c.was[1], set())
            stored.add((tuple(c.words), tuple(c.terms)))
        queries = {}
        for level, by_stored in found.items():
            clauses = []
            for was, files in by_stored.items():
                # Most have a word of their own: one look for them all.
                own = [words[0] for words, terms in files if len(words) == 1 and not terms]
                paths = [Query.term_set_query(self._schema, "path", own)] if own else []
                for words, terms in files:
                    if len(words) > 1 or terms:
                        both = [self._all("path", words), self._all("license", terms)]
                        need = [(Occur.Must, q) for q in both[: 2 if terms else 1]]
                        paths.append(Query.boolean_query(need))
                must = [
                    Query.term_query(self._schema, "permissive", 1),
                    Query.term_query(self._schema, "level", was),
                    Query.boolean_query([(Occur.Should, q) for q in paths]),
                ]
                clauses.append((Occur.Should, Query.boolean_query([(Occur.Must, q) for q in must])))
            queries[level] = Query.const_score_query(Query.boolean_query(clauses), 0.0)
        return queries

    def _licenses(self, n: int, snippet: int) -> int:
        """How many licenses the copies of a snippet have, as corrections.py has them."""
        ids = self._read(n, "SELECT DISTINCT file FROM locations WHERE snippet = ?", (snippet,))
        with self._sources_lock:
            files = self._sources.execute(
                "SELECT r.name, f.path, f.license, f.level FROM files f JOIN repos r ON"
                f" r.id = f.repo WHERE f.id IN ({','.join('?' * len(ids))})",
                [id for (id,) in ids],
            ).fetchall()
        corrected = (self._correction(*file) for file in files)
        return len(
            {c.expression if c else file[2] for c, file in zip(corrected, files, strict=True)}
        )

    def _rows(self, snippets: list[tuple[int, int]]) -> dict[tuple[int, int], tuple[Any, ...]]:
        """The rows of snippets, by (partition, id): its location's file row, the location, and
        the snippet's own, with its code decompressed."""
        found = []
        for n in {n for n, _ in snippets}:
            ids = [snippet for m, snippet in snippets if m == n]
            code = self._code[n](ids)
            rows = self._read(
                n,
                "SELECT l.file, l.start, l.end, l.symbol, s.id, s.hash, s.language, s.copies,"
                " s.repos, s.licenses FROM snippets s"
                " JOIN locations l ON l.snippet = s.id AND l.id = s.location"
                f" WHERE s.id IN ({','.join('?' * len(ids))})",
                ids,
            )
            found += [(n, row, code[row[4]]) for row in rows]
        files = self._files({row[0] for _, row, _ in found})
        if self._corrections:
            found = [
                (n, (*row[:9], self._licenses(n, row[4])) if row[7] > 1 else row, code)
                for n, row, code in found
            ]
        return {
            (n, row[4]): (files[row[0]], *row[1:4], *row[5:7], code, *row[7:])
            for n, row, code in found
        }


def _location(file: tuple[Any, ...], start: int, end: int, symbol: str) -> Location:
    """A location from its file's row (Index._files) and its lines."""
    repo, commit, stars, path, vendored, expression, choices = file[:7]
    permissive, shareable, level, conflict, evidence, notices, own_path_left_out = file[7:]
    evidence = json.loads(evidence)
    if own_path_left_out:  # build.py writes no path for evidence found in the file itself
        evidence = [e if "path" in e else {"kind": e["kind"], "path": path, **e} for e in evidence]
    return Location(
        repo,
        commit,
        stars,
        path,
        start,
        end,
        symbol,
        bool(vendored),
        f"https://github.com/{repo}/blob/{commit}/{quote(path)}#L{start}-L{end}",
        License(
            expression,
            json.loads(choices),
            bool(permissive),
            bool(shareable),
            level,
            bool(conflict),
            evidence,
            json.loads(notices),
        ),
    )


def _result(row: tuple[Any, ...], score: float, project: str | None = None) -> Result:
    location = _location(*row[:4])
    hash_, language, code, copies, repos, licenses = row[4:]
    # No license that lets it be shared (none found means all rights reserved): linked, not shown.
    shown = code if location.license.shareable else None
    fits = compatibility.verdict(project, location.license.choices) if project else None
    id = hash_.hex()[:ID_LENGTH]
    return Result(id, score, language, shown, location, copies, repos, licenses, fits)


def _firsts(n: int, searcher: tantivy.Searcher) -> list[int]:
    """The snippet of each segment's first document, checked: each segment must hold a run of
    consecutive snippets, or an address would name the wrong code."""

    def snippet(segment: int, doc: int) -> int:
        return int(searcher.doc(tantivy.DocAddress(segment, doc))["id"][0])

    firsts = [snippet(segment, 0) for segment in range(searcher.num_segments)]
    starts = sorted(firsts)
    for segment, first in enumerate(firsts):
        following = [start for start in starts if start > first]
        last = (following[0] if following else searcher.num_docs + 1) - 1
        if snippet(segment, last - first) != last:
            raise ValueError(f"partition {n}: a segment's documents are not consecutive snippets")
    return firsts


def buckets(n: int, partitions: int) -> range:
    """The buckets of partition n of an index cut into that many."""
    return range(n * BUCKETS // partitions, (n + 1) * BUCKETS // partitions)


def partition(bucket: int, partitions: int) -> int:
    """The partition a bucket is in: the last whose buckets start at it or before."""
    return ((bucket + 1) * partitions + BUCKETS - 1) // BUCKETS - 1


def connect(index: Path, n: int) -> sqlite3.Connection:
    """Partition n's records, read-only, with the index's sources attached as `sources`."""
    db = _open(index / "partitions" / str(n) / "records.sqlite")
    db.execute("ATTACH DATABASE ? AS sources", (_uri(index / "sources.sqlite"),))
    return db


def _has_table(db: sqlite3.Connection, name: str) -> bool:
    found = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"
    return db.execute(found, (name,)).fetchone() is not None


def _uri(path: Path) -> str:
    return f"{path.resolve().as_uri()}?mode=ro&immutable=1"


def _open(path: Path) -> sqlite3.Connection:
    """A database of the index, read-only. Its own cache is kept small: a search reads a few rows
    of each, and the pages are in the page cache already, so 2 MB a connection (SQLite's
    default) was a second copy of them."""
    db = sqlite3.connect(_uri(path), uri=True, check_same_thread=False)
    db.execute(f"PRAGMA cache_size = -{SQLITE_CACHE_KB}")
    return db


def random_reads(index: Path) -> None:
    """Have every map of the index's files read the page a search asks for, and no more.
    tantivy, numpy and the code blocks map their files without advice, so a page read from disk
    brings the 31 around it into the page cache, and a search reads small pieces at random: a
    term's entry, posting lists, 100 rows of vectors, 10 blocks of code. Linux only: the maps
    are found in /proc/self/maps, by the files they map (an index may be made of symlinks)."""
    if not hasattr(mmap, "MADV_RANDOM"):
        return
    try:
        maps = Path("/proc/self/maps").read_text()
    except OSError:  # not Linux, or not allowed: the index is read as before
        return
    import ctypes

    files = {
        os.path.realpath(os.path.join(directory, name))
        for directory, _, names in os.walk(index, followlinks=True)
        for name in names
    }
    libc = ctypes.CDLL(None, use_errno=True)
    libc.madvise.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
    for line in maps.splitlines():
        fields = line.split(maxsplit=5)
        if len(fields) == 6 and fields[5] in files:
            start, end = (int(address, 16) for address in fields[0].split("-"))
            libc.madvise(start, end - start, mmap.MADV_RANDOM)


class Code:
    """A partition's code, by snippet id. Blocks of BLOCK functions, each a zstd frame of how
    many it has (2 bytes), their lengths (4 bytes each) and their code, one after another in
    code.zst; code.npy has where each block starts and the last ends. A file of its own, not
    rows of records.sqlite: a block, ~4 KB, spilled over two of its pages, a fifth wasted."""

    def __init__(self, index: Path, n: int) -> None:
        here = index / "partitions" / str(n)
        self._starts = np.load(here / "code.npy")
        self._dictionary = dictionary(index)
        self._data: mmap.mmap | bytes = b""  # an empty file cannot be mapped
        if self._starts[-1]:
            with (here / "code.zst").open("rb") as f:
                self._data = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)

    def __call__(self, ids: Iterable[int]) -> dict[int, str]:
        out = {}
        for block, wanted in itertools.groupby(sorted(set(ids)), key=lambda i: (i - 1) // BLOCK):
            frame = self._data[self._starts[block] : self._starts[block + 1]]
            data = zstd.decompress(frame, zstd_dict=self._dictionary)
            (count,) = struct.unpack_from("<H", data)
            lengths = struct.unpack_from(f"<{count}I", data, 2)
            ends = list(itertools.accumulate(lengths, initial=2 + 4 * count))
            for i in wanted:
                at = i - 1 - BLOCK * block
                out[i] = data[ends[at] : ends[at + 1]].decode()
        return out


class CodeWriter:
    """Writes what Code reads, a function at a time in id order."""

    def __init__(self, here: Path, compressor: zstd.ZstdCompressor) -> None:
        self._file = (here / "code.zst").open("wb")
        self._here = here
        self._compressor = compressor
        self._block: list[bytes] = []
        self._starts = [0]

    def add(self, code: str) -> None:
        self._block.append(code.encode())
        if len(self._block) == BLOCK:
            self._flush()

    def close(self) -> None:
        if self._block:
            self._flush()
        self._file.close()
        np.save(self._here / "code.npy", np.array(self._starts, dtype=np.uint64))

    def _flush(self) -> None:
        head = struct.pack(f"<H{len(self._block)}I", len(self._block), *map(len, self._block))
        data = head + b"".join(self._block)
        frame = self._compressor.compress(data, zstd.ZstdCompressor.FLUSH_FRAME)
        self._file.write(frame)
        self._starts.append(self._starts[-1] + len(frame))
        self._block = []


def dictionary(index: Path) -> zstd.ZstdDict | None:
    """The zstd dictionary an index's code is compressed with (none for very little code)."""
    path = index / "code.zdict"
    return zstd.ZstdDict(path.read_bytes()) if path.exists() else None


def document(
    snippet: int,
    language: str,
    code: str,
    text: str,
    symbol: str,
    path: str,
    permissive: bool,
    level: str,
    choices: list[list[str]],
) -> tantivy.Document:
    """A snippet as the lexical index holds it. text: its comments and docstrings; path: its
    repository's name and its file's path."""
    doc = tantivy.Document()
    doc.add_unsigned("id", snippet)
    doc.add_text("symbol", " ".join(terms(symbol)))
    doc.add_text("doc", " ".join(terms(text)))
    doc.add_text("path", " ".join(terms(path)))
    doc.add_text("code", " ".join(terms(code)))
    doc.add_text("language", language)
    doc.add_unsigned("permissive", permissive)
    doc.add_text("level", level)
    for identifier in identifiers(code):
        doc.add_text("identifiers", identifier)
    for choice in choices:
        doc.add_text("license", " + ".join(sorted(spdx.lower() for spdx in choice)))
    return doc


def schema() -> tantivy.Schema:
    builder = tantivy.SchemaBuilder()
    builder.add_unsigned_field("id", stored=True)  # read with a result, never searched
    for field in FIELDS:
        builder.add_text_field(field, tokenizer_name="en_stem", index_option="freq")
    for field in ("language", "level", "license", "identifiers"):
        builder.add_text_field(field, tokenizer_name="raw", index_option="basic")
    builder.add_unsigned_field("permissive", indexed=True)
    return builder.build()
