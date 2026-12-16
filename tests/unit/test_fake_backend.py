"""The fake Jira and Confluence must match text the way the real APIs do."""

import httpx
import pytest

from app.retrieval.providers.jira_provider import JiraProvider
from eval.fake_backend import (
    CONFLUENCE_BASE_URL,
    JIRA_BASE_URL,
    FakeBackend,
    fake_search_backend,
)

PAGE = ' AND type = "page"'


@pytest.fixture
def backend() -> FakeBackend:
    backend = FakeBackend()
    backend.jira["issues"] = [
        {"key": key, "summary": text, "description": "", "status": "Open"}
        for key, text in [
            ("T-1", "slow redis blocks the api"),
            ("T-2", "redis password"),
            ("T-10", "slack handler"),
        ]
    ]
    backend.confluence["pages"] = [
        {"id": id_, "title": text, "excerpt": "", "body": ""}
        for id_, text in [
            ("1", "slow redis blocks the api"),
            ("2", "redis password"),
            ("3", "slack handler"),
        ]
    ]
    return backend


def jira(backend: FakeBackend, jql: str, limit: int = 5) -> list[str]:
    request = httpx.Request(
        "GET",
        f"{JIRA_BASE_URL}/rest/api/3/search/jql",
        params={"jql": jql, "maxResults": limit},
    )
    return [i["key"] for i in backend.handle(request).json()["issues"]]


def confluence(backend: FakeBackend, cql: str, limit: int = 5) -> list[str]:
    request = httpx.Request(
        "GET",
        f"{CONFLUENCE_BASE_URL}/wiki/rest/api/search",
        params={"cql": cql, "limit": limit},
    )
    return [r["content"]["id"] for r in backend.handle(request).json()["results"]]


@pytest.mark.parametrize(
    ("clauses", "expected"),
    [
        ('text ~ "redis"', [2, 1]),
        # Every word of a clause is needed, in any order.
        ('text ~ "slow redis"', [1]),
        ('text ~ "api slow"', [1]),
        ('text ~ "redis slack"', []),
        # Small words are ignored, question words are not.
        ('text ~ "password for redis"', [2]),
        ('text ~ "how redis"', []),
        # With OR, one matching clause is enough.
        ('text ~ "slack" OR text ~ "password"', [3, 2]),
        ('text ~ "redis slack" OR text ~ "slow api"', [1]),
        ('text ~ "zebra" OR text ~ "slack" OR text ~ "slow"', [3, 1]),
        # An escaped quote does not end the clause.
        (r'text ~ "say \"redis\" password"', []),
        (r'text ~ "\"redis\" password"', [2]),
        ('text ~ ""', []),
    ],
)
def test_matching(backend, clauses, expected) -> None:
    jira_ids = {1: "T-1", 2: "T-2", 3: "T-10"}

    assert jira(backend, clauses) == [jira_ids[n] for n in expected]
    assert confluence(backend, f"({clauses}){PAGE}") == [str(n) for n in expected]


def test_one_clause_needs_no_brackets_in_cql(backend) -> None:
    assert confluence(backend, f'text ~ "slow redis"{PAGE}') == ["1"]


def test_limit_cuts_by_age_not_by_relevance(backend) -> None:
    query = 'text ~ "slow" OR text ~ "redis" OR text ~ "slack"'

    # T-1 matches two words, but T-10 is newer. The number is compared, not text.
    assert jira(backend, query, limit=1) == ["T-10"]
    assert confluence(backend, f"({query}){PAGE}", limit=1) == ["3"]


@pytest.mark.parametrize(
    "jql", ["", "redis", 'summary ~ "redis"', 'text ~ "a" AND text ~ "b"']
)
def test_unknown_jql_fails_loudly(backend, jql) -> None:
    with pytest.raises(AssertionError, match="cannot parse"):
        jira(backend, jql)


@pytest.mark.parametrize(
    "cql", ['text ~ "redis"', f'text ~ "redis" OR text ~ "slack"{PAGE}']
)
def test_cql_needs_the_page_filter_for_all_clauses(backend, cql) -> None:
    with pytest.raises(AssertionError, match="fake backend expects"):
        confluence(backend, cql)


@pytest.mark.asyncio
async def test_rejected_query_fails_the_run(monkeypatch) -> None:
    def reject(jql: str):
        raise AssertionError("cannot parse")

    monkeypatch.setattr("eval.fake_backend._parse_jql", reject)

    with pytest.raises(AssertionError, match="cannot parse"):
        with fake_search_backend():
            # The provider catches the error and returns no results.
            assert await JiraProvider().search(["redis"]) == []


def test_missing_limit_fails_loudly(backend) -> None:
    for url, params in [
        (f"{JIRA_BASE_URL}/rest/api/3/search/jql", {"jql": 'text ~ "redis"'}),
        (
            f"{CONFLUENCE_BASE_URL}/wiki/rest/api/search",
            {"cql": f'text ~ "redis"{PAGE}'},
        ),
    ]:
        with pytest.raises(AssertionError, match="expects the parameter"):
            backend.handle(httpx.Request("GET", url, params=params))
