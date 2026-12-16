import json
import logging

import anthropic
import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings, settings
from app.llm.errors import EmptyModelResponse
from app.retrieval.query_generator import _deterministic_queries, generate_queries

# "tables" is a table intent word, so this question has five built-in queries.
TABLE_QUESTION = "main tables involved with workflows"
BUILTIN = [
    "main tables involved workflows",
    "SELECT FROM JOIN workflows",
    "queryExecute FROM workflows",
    "DAO workflows table",
    "INSERT INTO UPDATE workflows",
]


@pytest.fixture
def generate(monkeypatch):
    """Run generate_queries() with a fixed LLM reply (a list or raw text)."""
    monkeypatch.setattr(settings, "retrieval_max_builtin_queries", 2)

    def run(question: str, reply: list[str] | str) -> list[str]:
        text = reply if isinstance(reply, str) else json.dumps(reply)
        monkeypatch.setattr(
            "app.retrieval.query_generator.ask_llm", lambda query, fast=True: text
        )
        return generate_queries(question)

    return run


def test_generate_queries_prioritizes_table_fallback_terms(generate):
    # Built-in queries used to fill every slot before the LLM's. Now only the
    # first two go ahead of it, and the rest fill the slots it leaves empty.
    queries = generate(TABLE_QUESTION, ["workflow setup"])

    assert queries == [*BUILTIN[:2], "workflow setup", *BUILTIN[2:4]]


def test_intent_leaves_three_slots_for_the_llm(generate):
    queries = generate(TABLE_QUESTION, ["h1", "h2", "h3", "h4", "h5"])

    assert queries == [*BUILTIN[:2], "h1", "h2", "h3"]


def test_duplicate_of_a_builtin_query_does_not_take_a_slot(generate):
    queries = generate(TABLE_QUESTION, [BUILTIN[0], "h1", "h2", "h3"])

    assert queries == [*BUILTIN[:2], "h1", "h2", "h3"]


@pytest.mark.parametrize("reply", [[], ["", "  "], "not json", '{"a": 1}'])
def test_intent_without_usable_llm_queries_uses_builtin_only(generate, reply):
    assert generate(TABLE_QUESTION, reply) == BUILTIN


def test_no_intent_keeps_llm_queries_first(generate):
    question = "thumbnail generation size"

    assert generate(question, ["h1", "h2"]) == ["h1", "h2", question]


def test_zero_puts_builtin_queries_after_the_llm(generate, monkeypatch):
    monkeypatch.setattr(settings, "retrieval_max_builtin_queries", 0)

    assert generate(TABLE_QUESTION, ["h1", "h2"]) == ["h1", "h2", *BUILTIN[:3]]


@pytest.mark.parametrize("limit", [0, 2, 5, 9])
@pytest.mark.parametrize("question", [TABLE_QUESTION, "thumbnail generation size"])
def test_never_more_than_five_queries(generate, monkeypatch, limit, question):
    monkeypatch.setattr(settings, "retrieval_max_builtin_queries", limit)

    queries = generate(question, [f"h{n}" for n in range(8)])

    assert len(queries) == len(set(queries)) == 5


def test_builtin_fixture_matches_the_code():
    assert _deterministic_queries(TABLE_QUESTION) == BUILTIN


def test_negative_limit_is_rejected():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, retrieval_max_builtin_queries=-1)


def test_generate_queries_keeps_llm_queries_for_non_table_question(generate):
    queries = generate(
        "how does thumbnail generation work",
        ["thumbnail generation", "image resize service"],
    )

    assert "thumbnail generation" in queries
    assert "image resize service" in queries


def test_question_words_are_not_used_as_search_terms(monkeypatch):
    # The code's defaults, so a local .env cannot change the result.
    defaults = Settings.model_fields["retrieval_query_stopwords"].default
    monkeypatch.setattr(settings, "retrieval_query_stopwords", defaults)

    table = _deterministic_queries("Which database tables store orders and customers?")
    how = _deterministic_queries("How does the orders service retry payments?")

    assert len(table) == 5
    assert not any("which" in q.lower().split() for q in table)
    assert how == ["orders service retry payments"]


REQUEST = httpx.Request("POST", "https://api.anthropic.com/v1/messages")


@pytest.mark.parametrize(
    ("error", "logged"),
    [
        (EmptyModelResponse("no text"), "EmptyModelResponse"),
        (
            anthropic.APIStatusError(
                "secret detail",
                response=httpx.Response(529, request=REQUEST),
                body=None,
            ),
            "APIStatusError (HTTP 529)",
        ),
        (
            anthropic.APIConnectionError(message="secret detail", request=REQUEST),
            "APIConnectionError",
        ),
        (anthropic.APITimeoutError(request=REQUEST), "APITimeoutError"),
    ],
)
def test_llm_failure_falls_back_to_builtin_queries(
    monkeypatch, caplog, error, logged
) -> None:
    def fail(query, fast):
        raise error

    monkeypatch.setattr("app.retrieval.query_generator.ask_llm", fail)

    with caplog.at_level(logging.WARNING, logger="app.retrieval.query_generator"):
        assert generate_queries(TABLE_QUESTION) == BUILTIN

    # Only the error type and status: no exception text and no question.
    assert [r.getMessage() for r in caplog.records] == [
        f"query generation failed, using built-in queries only: {logged}"
    ]


@pytest.mark.parametrize(
    "error",
    [
        ValueError("no API key"),
        # Another anthropic.APIError, which is deliberately not caught.
        anthropic.APIResponseValidationError(
            response=httpx.Response(200, request=REQUEST), body=None
        ),
    ],
)
def test_other_errors_still_propagate(monkeypatch, error) -> None:
    def fail(query, fast):
        raise error

    monkeypatch.setattr("app.retrieval.query_generator.ask_llm", fail)

    with pytest.raises(type(error)):
        generate_queries(TABLE_QUESTION)
