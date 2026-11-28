"""A corpus of GitHub repositories, each pinned to a commit.

The corpus is the most-starred repositories whose main language is the one asked for, forks left
out, as GitHub's search ranked them when they were pinned: a number of them per language, or all
with at least a number of stars. A corpus grows by tiers, each pinned when it was added, and a
repository keeps the commit it was first pinned at. The pinned file is the corpus: building
from it needs no API and no token, only each commit's tarball, and the commit id that `git archive`
writes into the tarball's pax header shows the tarball is that commit.

Stars pick projects, not code. Of the 10,916 repositories pinned by 2026-10-29, 213 were
collections (lists of links, books, courses, interview practice) and 123 had almost no code
(relevance): a search result like them is left out and the next one taken. And 65 were mostly
another, more-starred one again, the Linux kernel's tree four times among them (a board vendor's,
a cloud's): 270,881 functions near copies of others, 3.4 M of the 45.8 M places functions are
found. A copy shows only once its tarball is staged (shadows), so it is left out after a build,
for the next. The corpus lists what it left out and why, and a tier added later does not take it
back.
"""

import gzip
import json
import re
import tarfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

import numpy as np

from provgrep.fetch import USER_AGENT, download, unpack

GRAPHQL = "https://api.github.com/graphql"
# Larger repositories are mostly assets or data; they are left out of a build and listed.
MAX_TARBALL = 400 << 20
# A page of 100 with each one's topics and languages takes search past its 10 s (a 502 every
# time, 2026-11-27); 25 take about 6 s.
_REPOSITORY = """
  nameWithOwner stargazerCount description
  primaryLanguage { name }
  licenseInfo { spdxId }
  repositoryTopics(first: 10) { nodes { topic { name } } }
  languages(first: 5, orderBy: {field: SIZE, direction: DESC}) { edges { size node { name } } }
  defaultBranchRef { target { ... on Commit { oid committedDate } } }
"""
_SEARCH = f"""
query($q: String!, $after: String) {{
  search(query: $q, type: REPOSITORY, first: 25, after: $after) {{
    pageInfo {{ hasNextPage endCursor }}
    nodes {{ ... on Repository {{ {_REPOSITORY} }} }}
  }}
}}
"""
_LOOKUPS = 25  # repositories asked for at once by irrelevant()

# Collections rather than a project's code: lists of links, books, courses, interview practice,
# personal configuration. Their functions are exercises or none, and each takes a library's place
# in its language's count. Told by the words of the name (`free-programming-books`: books), the
# description, and the few topics only such repositories take: generic ones (tutorial, list,
# ebooks) are on games and libraries too.
_COLLECTION_WORDS = {
    *("book", "books", "course", "courses", "tutorial", "tutorials", "handbook", "roadmap"),
    *("interview", "interviews", "leetcode", "cheatsheet", "cheatsheets", "dotfiles"),
}
_COLLECTION_TOPICS = {
    *("awesome", "awesome-list", "awesome-lists", "cheatsheet", "cheatsheets"),
    *("interview", "interview-preparation", "interview-questions", "coding-interview"),
    *("leetcode", "leetcode-solutions"),
}
_COLLECTION_TEXT = re.compile(
    r"\b(curated|awesome) list|\blist of (awesome|useful|free|curated)|interview questions"
    r"|cheat ?sheets?\b",
    re.IGNORECASE,
)
# Languages GitHub counts that hold no functions to search: markup and notebooks (whose cells
# are not staged).
_NOT_CODE = frozenset(
    {"HTML", "CSS", "SCSS", "Sass", "Less", "Stylus", "TeX", "Jupyter Notebook", "Roff", "MDX"}
)
# Bytes of code (GitHub's count, of its five largest languages) under which a repository is left
# out. Of the 10,903 repositories pinned by 2026-10-29, the 123 under it gave the index 263
# functions in all; at 20,000 bytes, 468 gave 6,528, tiny libraries among them.
MIN_CODE = 5_000
# Two repositories are one again when this share of each one's own functions (not vendored) are
# the other's. At 0.6, 65 of the corpus pinned by 2026-10-29 (270,881 functions of their own); at
# 0.5, 95 (518,150), but among them v8/v8 and SynEdit, libraries more-starred applications hold
# whole (node, HeidiSQL).
COPY_SHARE = 0.6


def relevance(node: dict[str, Any]) -> str | None:
    """Why a search result is not a project's code to index (a collection, little code), or None
    if it is. Mirrors are kept: GitHub's are of projects hosted elsewhere (gcc, Blender, Wine)."""
    topics = {t["topic"]["name"] for t in (node.get("repositoryTopics") or {}).get("nodes", ())}
    words = re.findall(r"[a-z0-9]+", node["nameWithOwner"].split("/")[1].lower())
    if (
        topics & _COLLECTION_TOPICS
        or (words[:1] == ["awesome"] and len(words) > 1)  # awesome-go, not awesomeWM's awesome
        or _COLLECTION_WORDS.intersection(words)
        or _COLLECTION_TEXT.search(node.get("description") or "")
    ):
        return "collection"
    # Some repositories have no languages: GitHub did not count them, not none.
    edges = (node.get("languages") or {}).get("edges") or ()
    code = sum(e["size"] for e in edges if e["node"]["name"] not in _NOT_CODE)
    return "little code" if edges and code < MIN_CODE else None


@dataclass(frozen=True)
class Repo:
    name: str  # owner/repo
    commit: str
    committed: str  # the commit's date as git records it
    stars: int  # when pinned
    language: str  # GitHub's main language for it, the one it was chosen for
    license: str | None  # what GitHub detects at the root, kept as outside evidence

    @property
    def purl(self) -> str:
        return f"pkg:github/{self.name.lower()}@{self.commit}"

    def url(self, path: str = "", lines: tuple[int, int] | None = None) -> str:
        """The repository at its pinned commit, or one of its files, or lines of a file."""
        if not path:
            return f"https://github.com/{self.name}/tree/{self.commit}"
        anchor = f"#L{lines[0]}-L{lines[1]}" if lines else ""
        return f"https://github.com/{self.name}/blob/{self.commit}/{path}{anchor}"


def pin(
    languages: list[str],
    out: Path,
    token: str,
    count: int | None,
    min_stars: int = 0,
    add: bool = False,
) -> int:
    """Write the `count` most-starred repositories of each language (all of them with None)
    that have at least min_stars stars and are a project's code (relevance), each at its default
    branch's head, most-starred first; return how many. With add, as a tier added to the corpus
    in out: the repositories it has keep their commits and are not counted, and those it left out
    stay out."""
    corpus: dict[str, Any] = {"tiers": [], "repos": [], "left_out": {}}
    if add and out.exists():
        corpus |= json.loads(out.read_text(encoding="utf-8"))
    repos = {r["name"].lower(): r for r in corpus["repos"]}
    left_out: dict[str, str] = corpus["left_out"]
    before = len(repos)
    skipped: dict[str, int] = {}
    for language in languages:
        found, left = _top(language, count, min_stars, token)
        for repo in found:
            if repo.name.lower() not in left_out:
                repos.setdefault(repo.name.lower(), asdict(repo))
        for name, reason in left.items():
            if name.lower() not in repos:
                left_out.setdefault(name.lower(), reason)
                skipped[reason] = skipped.get(reason, 0) + 1
    corpus["tiers"].append(
        {
            "pinned": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "languages": languages,
            "per_language": count,
            "min_stars": min_stars,
            "repos": len(repos) - before,
            "left_out": dict(sorted(skipped.items())),
        }
    )
    _write(out, corpus["tiers"], repos.values(), left_out)
    return len(repos) - before


def _write(
    out: Path, tiers: list[Any], repos: Iterable[dict[str, Any]], left_out: dict[str, str]
) -> None:
    pinned = {
        "tiers": tiers,
        "repos": sorted(repos, key=lambda r: (-r["stars"], r["name"].lower())),
        "left_out": dict(sorted(left_out.items())),
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(pinned, indent=1) + "\n", encoding="utf-8")


def irrelevant(repos: list[Repo], token: str) -> dict[str, str]:
    """The repositories, of a corpus pinned before relevance() was, that it would leave out as
    GitHub has them now; name -> why. One GitHub no longer has is not judged: its pinned commit is
    fetched or not at build time."""
    found: dict[str, str] = {}
    for start in range(0, len(repos), _LOOKUPS):
        batch = repos[start : start + _LOOKUPS]
        asks = (
            f"r{i}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)})"
            f" {{ {_REPOSITORY} }}"
            for i, (owner, name) in enumerate(r.name.split("/", 1) for r in batch)
        )
        data = _graphql("query { " + " ".join(asks) + " }", {}, token)
        for i, repo in enumerate(batch):
            if (node := data.get(f"r{i}")) and (reason := relevance(node)):
                found[repo.name] = reason
    return found


def leave_out(path: Path, reasons: dict[str, str]) -> int:
    """Move the corpus' repositories named in reasons to what it leaves out; return how many."""
    corpus = json.loads(path.read_text(encoding="utf-8"))
    wanted = {name.lower(): reason for name, reason in reasons.items()}
    kept = [r for r in corpus["repos"] if r["name"].lower() not in wanted]
    left_out = corpus.get("left_out", {})
    for r in corpus["repos"]:
        if (name := r["name"].lower()) in wanted:
            left_out[name] = wanted[name]
    _write(path, corpus["tiers"], kept, left_out)
    return len(corpus["repos"]) - len(kept)


def shadows(repos: list[Repo], staging: Path, jobs: int | None = None) -> dict[str, str]:
    """The repositories, of the corpus' staged ones, that are mostly another, more-starred one
    again: COPY_SHARE of the functions each has as its own (not vendored) are the other's, both
    ways. One way only is a library's code held, undetected as vendored, by an application with
    more stars (spdlog in node), not a copy. repos are in corpus order, the most starred first;
    name -> why."""
    from multiprocessing import Pool

    from provgrep import stage

    if not repos:
        return {}
    with Pool(jobs) as pool:
        staged = pool.map(_own_hashes, [str(stage.path(staging, repo)) for repo in repos], 4)
    hashes = np.concatenate(staged)
    ranks = np.repeat(np.arange(len(repos), dtype=np.int64), [len(h) for h in staged])
    order = np.lexsort((ranks, hashes))
    hashes, ranks = hashes[order], ranks[order]
    starts = np.flatnonzero(np.r_[True, hashes[1:] != hashes[:-1]])
    first = np.repeat(ranks[starts], np.diff(np.r_[starts, len(hashes)]))  # who had it first
    copied = first < ranks
    pairs, shared = np.unique(ranks[copied] * len(repos) + first[copied], return_counts=True)
    copy, original = np.divmod(pairs, len(repos))
    own = np.bincount(ranks, minlength=len(repos))
    mostly = (shared >= COPY_SHARE * own[copy]) & (shared >= COPY_SHARE * own[original])
    return {
        repos[c].name: f"copy of {repos[o].name} ({n / own[c]:.0%} of its functions)"
        for c, o, n in zip(copy[mostly], original[mostly], shared[mostly], strict=True)
    }


def _own_hashes(path: str) -> Any:
    """The distinct hashes (first 8 bytes) of a staged repository's functions outside vendored
    files; none if it was not staged."""
    found: set[int] = set()
    if Path(path).exists():
        with gzip.open(path, "rt", encoding="utf-8") as lines:
            for line in lines:  # a file each, then the count of files by kind
                if not (f := json.loads(line)).get("vendored"):
                    found.update(int(u["hash"][:16], 16) for u in f.get("units", ()))
    return np.array(sorted(found), dtype=np.uint64)


def _top(
    language: str, count: int | None, min_stars: int, token: str
) -> tuple[list[Repo], dict[str, str]]:
    """The `count` most-starred relevant repositories, and the ones left out above the fewest
    stars kept, with why. Search returns at most 1000 results per query, so it is asked again at
    or below the fewest stars seen, until enough repositories are found or there are no more."""
    found: dict[str, Repo] = {}
    left: dict[str, tuple[int, str]] = {}
    stars = f"stars:>={min_stars}"
    name = f'"{language}"' if " " in language else language  # "Common Lisp"
    while count is None or len(found) < count:
        before = len(found) + len(left)
        query = f"language:{name} fork:false {stars} sort:stars-desc"
        for node in _search(query, token):
            target = (node.get("defaultBranchRef") or {}).get("target")
            if not target or node["nameWithOwner"] in found or node["nameWithOwner"] in left:
                continue  # an empty repository has no commit to pin
            if reason := relevance(node):
                left[node["nameWithOwner"]] = (node["stargazerCount"], reason)
                continue
            found[node["nameWithOwner"]] = Repo(
                node["nameWithOwner"],
                target["oid"],
                target["committedDate"],
                node["stargazerCount"],
                (node.get("primaryLanguage") or {}).get("name") or language,
                (node.get("licenseInfo") or {}).get("spdxId") or None,
            )
        if len(found) + len(left) == before:
            break
        fewest = min([r.stars for r in found.values()] + [s for s, _ in left.values()])
        stars = f"stars:{min_stars}..{fewest}"
    kept = sorted(found.values(), key=lambda r: (-r.stars, r.name.lower()))[:count]
    cut = kept[-1].stars if kept and count is not None and len(kept) == count else min_stars
    return kept, {n: why for n, (s, why) in left.items() if s >= cut}


def load(path: Path) -> list[Repo]:
    return [Repo(**r) for r in json.loads(path.read_text(encoding="utf-8"))["repos"]]


def tree(repo: Repo, work: Path, keep: Callable[[PurePosixPath], bool]) -> Path:
    """Download the pinned commit into work and unpack the files `keep` wants; return the root.
    work is the caller's to remove: the tarball is not kept, what is built from it is."""
    archive = download(
        [f"https://codeload.github.com/{repo.name}/tar.gz/{repo.commit}"],
        None,
        work / "archive.tar.gz",
        MAX_TARBALL,
    )
    with tarfile.open(archive) as tar:
        if (commit := tar.pax_headers.get("comment")) != repo.commit:
            raise ValueError(f"{repo.name}: the tarball is commit {commit}, not {repo.commit}")
    # Member names start with the archive's top directory, `repo-<sha>/`.
    return unpack(
        archive, work / "tree", lambda name: keep(PurePosixPath(*PurePosixPath(name).parts[1:]))
    )


def _search(query: str, token: str) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    after = None
    while True:
        data = _graphql(_SEARCH, {"q": query, "after": after}, token)["search"]
        nodes += data["nodes"]
        if not data["pageInfo"]["hasNextPage"]:
            return nodes
        after = data["pageInfo"]["endCursor"]


def _graphql(query: str, variables: dict[str, Any], token: str) -> dict[str, Any]:
    body = json.dumps({"query": query, "variables": variables}).encode()
    headers = {"Authorization": f"bearer {token}", "User-Agent": USER_AGENT}
    for attempt in range(4):
        request = urllib.request.Request(GRAPHQL, body, headers)
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                reply = json.load(response)
        except urllib.error.HTTPError as e:
            # Search times out now and then with a 502; anything else is not worth retrying.
            if e.code < 500 or attempt == 3:
                raise
            time.sleep(2**attempt)
            continue
        except OSError:  # a dropped connection (URLError), as in a long pin
            if attempt == 3:
                raise
            time.sleep(2**attempt)
            continue
        # A repository asked for by name that is gone is a NOT_FOUND error beside the others' data
        if any(e.get("type") != "NOT_FOUND" for e in reply.get("errors", ())):
            raise RuntimeError(f"GitHub: {reply['errors']}")
        data: dict[str, Any] = reply["data"]
        return data
    raise AssertionError("unreachable")
