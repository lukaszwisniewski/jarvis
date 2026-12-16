"""The JQL and CQL that the Jira and Confluence connectors send."""

import httpx
import pytest

from app.config import Settings, settings
from app.connectors.atlassian_query import build_text_search
from app.connectors.confluence import ConfluenceConnector
from app.connectors.jira import JiraConnector
from eval.fake_backend import fake_search_backend


@pytest.fixture(autouse=True)
def default_stopwords(monkeypatch):
    # The code's defaults, so a local .env cannot change the result.
    defaults = Settings.model_fields["retrieval_query_stopwords"].default
    monkeypatch.setattr(settings, "retrieval_query_stopwords", defaults)


@pytest.fixture
def sent(monkeypatch) -> list[httpx.QueryParams]:
    """Answer every request with no results and record its parameters."""
    params: list[httpx.QueryParams] = []

    def answer(request: httpx.Request) -> httpx.Response:
        params.append(request.url.params)
        return httpx.Response(200, json={"issues": [], "results": []})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(answer), **kwargs),
    )
    monkeypatch.setattr(JiraConnector, "JIRA_BASE_URL", "https://jira.test")
    monkeypatch.setattr(ConfluenceConnector, "CONFLUENCE_BASE_URL", "https://wiki.test")
    return params


@pytest.mark.parametrize(
    ("query", "words"),
    [
        ("slack handler blocking", ["slack", "handler", "blocking"]),
        # Stopwords and words of one or two letters are left out.
        ("How does the API retry if it is slow?", ["api", "retry", "slow"]),
        # Order of appearance, no duplicates.
        ("worker queue Worker redis queue", ["worker", "queue", "redis"]),
        # At most six.
        (
            "one1 two2 three3 four4 five5 six6 seven7",
            ["one1", "two2", "three3", "four4", "five5", "six6"],
        ),
        # Quotes and operators in the query cannot change the search.
        ('say "redis" OR\ntext ~ "slow"', ["say", "redis", "text", "slow"]),
    ],
)
def test_one_clause_per_keyword(query, words) -> None:
    expected = " OR ".join(f'text ~ "{word}"' for word in words)

    assert build_text_search(query) == expected


def test_quotes_are_escaped(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.connectors.atlassian_query._extract_keywords", lambda query: ['a"b']
    )

    assert build_text_search("anything") == r'text ~ "a\"b"'


@pytest.mark.asyncio
async def test_jql_and_limit(sent) -> None:
    await JiraConnector().search("slack handler blocking")

    assert [p["jql"] for p in sent] == [
        'text ~ "slack" OR text ~ "handler" OR text ~ "blocking"'
    ]
    assert sent[0]["maxResults"] == "5"


@pytest.mark.asyncio
async def test_cql_and_limit(sent) -> None:
    await ConfluenceConnector().search("slack handler")

    assert [p["cql"] for p in sent] == [
        '(text ~ "slack" OR text ~ "handler") AND type = "page"'
    ]
    assert sent[0]["limit"] == "5"


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["", "   ", "how does the", "?!"])
async def test_no_keywords_means_no_request(sent, query) -> None:
    assert await JiraConnector().search(query) == []
    assert await ConfluenceConnector().search(query) == []
    assert sent == []


@pytest.mark.asyncio
async def test_fake_backend_understands_what_the_connectors_send() -> None:
    # No corpus document has all of these words. The context manager fails if
    # the fake backend cannot parse a query.
    query = 'why do "duplicate" charges happen in stripe zebra'

    with fake_search_backend():
        issues = await JiraConnector().search(query)
        pages = await ConfluenceConnector().search(query)

    assert "ORD-101" in [issue["key"] for issue in issues]
    assert "1002" in [page["content"]["id"] for page in pages]
