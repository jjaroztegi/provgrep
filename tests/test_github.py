import gzip
import json
import re
from pathlib import Path
from typing import Any

import pytest

from provgrep import github


def test_a_star_threshold_pins_past_searchs_1000_results(monkeypatch: pytest.MonkeyPatch) -> None:
    stars = [5000 - n for n in range(2500)]  # more than one search returns, 2,501 to 5,000 stars
    asked = []

    def search(query: str, token: str) -> list[dict[str, Any]]:
        asked.append(query)
        window = re.search(r"stars:(?:>=(\d+)|(\d+)\.\.(\d+))", query)
        assert window is not None
        at_least, low, high = window.groups()
        lo, hi = (int(at_least), 10**9) if at_least else (int(low), int(high))
        shown = [s for s in stars if lo <= s <= hi][:1000]  # as GitHub, at most 1000
        return [
            {
                "nameWithOwner": f"o/r{s}",
                "stargazerCount": s,
                "defaultBranchRef": {"target": {"oid": "a" * 40, "committedDate": "2026"}},
            }
            for s in shown
        ]

    monkeypatch.setattr(github, "_search", search)
    found, _ = github._top("c", None, 3000, "token")
    assert len(found) == 2001  # every repository with 3,000 stars or more, and no other
    assert asked[0] == "language:c fork:false stars:>=3000 sort:stars-desc"
    assert asked[1] == "language:c fork:false stars:3000..4001 sort:stars-desc"
    assert len(github._top("c", 10, 0, "token")[0]) == 10


def test_a_tier_added_keeps_the_commits_the_corpus_has(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def top(commit: str) -> Any:
        def found(language: str, count: int | None, min_stars: int, token: str) -> Any:
            names = {"c": ["o/old", "o/new"], "zig": ["o/zag"]}[language]
            return [github.Repo(n, commit, "2026", 100, language, None) for n in names], {}

        return found

    out = tmp_path / "github.json"
    monkeypatch.setattr(github, "_top", top("a" * 40))
    github.pin(["zig"], out, "token", 500)
    monkeypatch.setattr(github, "_top", top("b" * 40))
    assert github.pin(["c"], out, "token", None, 1000, add=True) == 2
    commits = {r.name: r.commit for r in github.load(out)}
    assert commits == {"o/zag": "a" * 40, "o/old": "b" * 40, "o/new": "b" * 40}
    tiers = json.loads(out.read_text(encoding="utf-8"))["tiers"]
    assert [(t["languages"], t["repos"]) for t in tiers] == [(["zig"], 1), (["c"], 2)]
    assert github.pin(["zig"], out, "token", 500, add=True) == 0  # o/zag stays at its commit
    assert {r.name: r.commit for r in github.load(out)}["o/zag"] == "a" * 40


def node(name: str, stars: int = 100, **extra: Any) -> dict[str, Any]:
    """A search result as _SEARCH asks for it, of a library with plenty of code."""
    return {
        "nameWithOwner": name,
        "stargazerCount": stars,
        "description": "A fast JSON parser",
        "repositoryTopics": {"nodes": [{"topic": {"name": "json"}}]},
        "languages": {"edges": [{"size": 900_000, "node": {"name": "C"}}]},
        "defaultBranchRef": {"target": {"oid": "a" * 40, "committedDate": "2026"}},
    } | extra


def test_relevance_tells_a_project_from_a_collection() -> None:
    assert github.relevance(node("o/yyjson")) is None
    assert github.relevance(node("o/awesome-go")) == "collection"
    assert github.relevance(node("o/free-programming-books")) == "collection"
    assert github.relevance(node("o/tech-interview-handbook")) == "collection"
    topics = {"nodes": [{"topic": {"name": "awesome-list"}}]}
    assert github.relevance(node("o/stuff", repositoryTopics=topics)) == "collection"
    described = node("o/stuff", description="A curated list of Rust code and resources")
    assert github.relevance(described) == "collection"
    # Words inside a word are not the word; awesome is a list's first word, not any word.
    assert github.relevance(node("o/storybook")) is None
    assert github.relevance(node("o/Font-Awesome")) is None
    assert github.relevance(node("awesomeWM/awesome")) is None
    assert github.relevance(node("o/___")) is None  # a name of no letters or digits
    markup = {
        "edges": [
            {"size": 5_000_000, "node": {"name": "HTML"}},
            {"size": 3_000, "node": {"name": "JavaScript"}},
        ]
    }
    assert github.relevance(node("o/site", languages=markup)) == "little code"
    assert github.relevance(node("o/os", languages={"edges": []})) is None  # not counted


def test_the_count_is_of_relevant_repositories(monkeypatch: pytest.MonkeyPatch) -> None:
    nodes = [node("o/a", 900), node("o/awesome-a", 800), node("o/b", 700), node("o/c", 600)]
    nodes += [node("o/awesome-d", 500)]
    monkeypatch.setattr(github, "_search", lambda query, token: nodes)
    found, left = github._top("c", 3, 0, "token")
    assert [r.name for r in found] == ["o/a", "o/b", "o/c"]
    assert left == {"o/awesome-a": "collection"}  # o/awesome-d is below the last one kept


def test_what_a_corpus_left_out_stays_out(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    nodes = [node("o/lib", 900), node("o/awesome-lib", 800), node("o/fork-of-lib", 700)]
    monkeypatch.setattr(github, "_search", lambda query, token: nodes)
    out = tmp_path / "github.json"
    assert github.pin(["c"], out, "token", 10) == 2
    assert github.leave_out(out, {"o/fork-of-lib": "copy of o/lib"}) == 1
    assert github.pin(["c"], out, "token", 10, add=True) == 0
    corpus = json.loads(out.read_text(encoding="utf-8"))
    assert [r["name"] for r in corpus["repos"]] == ["o/lib"]
    assert corpus["left_out"] == {"o/awesome-lib": "collection", "o/fork-of-lib": "copy of o/lib"}
    assert corpus["tiers"][0]["left_out"] == {"collection": 1}


def test_a_repository_of_copied_functions_is_a_shadow(tmp_path: Path) -> None:
    from provgrep import stage

    def staged(repo: github.Repo, files: list[tuple[bool, range]]) -> github.Repo:
        with gzip.open(stage.path(tmp_path, repo), "wt", encoding="utf-8") as f:
            for vendored, functions in files:
                units = [{"hash": f"{n:016x}" + "0" * 48} for n in functions]
                f.write(json.dumps({"vendored": vendored, "units": units}) + "\n")
            f.write(json.dumps({"kinds": {"code": len(files)}}) + "\n")
        return repo

    def repo(name: str) -> github.Repo:
        return github.Repo(name, "a" * 40, "2026", 1, "C", None)

    repos = [
        staged(repo("o/kernel"), [(False, range(100))]),
        staged(repo("vendor/kernel"), [(False, range(10, 100)), (False, range(500, 520))]),
        # Vendored code is no one's own: the copy is not counted, nor is the library it came
        # from a copy of it.
        staged(
            repo("o/app"),
            [(True, range(100)), (True, range(2000, 2010)), (False, range(1000, 1050))],
        ),
        staged(repo("o/library"), [(False, range(2000, 2010))]),
        # A library an application with more stars holds as its own: a copy one way only.
        staged(repo("o/application"), [(False, range(3000, 3100)), (False, range(4000, 4010))]),
        staged(repo("o/embedded-library"), [(False, range(4000, 4010))]),
        repo("o/not-staged"),
    ]
    assert github.shadows(repos, tmp_path, 2) == {
        "vendor/kernel": "copy of o/kernel (82% of its functions)"
    }


def test_a_pinned_collection_is_found_and_a_gone_repository_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repos = [github.Repo(n, "c", "2026", 9, "C", None) for n in ("o/lib", "o/awesome-c", "o/gone")]
    asked: list[str] = []

    def graphql(query: str, variables: dict[str, Any], token: str) -> dict[str, Any]:
        asked.append(query)
        return {"r0": node("o/lib"), "r1": node("o/awesome-c"), "r2": None}

    monkeypatch.setattr(github, "_graphql", graphql)
    assert github.irrelevant(repos, "token") == {"o/awesome-c": "collection"}
    assert len(asked) == 1
    assert 'r2: repository(owner: "o", name: "gone")' in asked[0]
