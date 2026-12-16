import pytest

from app.config import settings
from app.retrieval import query_generator
from eval.consistency_metrics import (
    jaccard,
    parse_haiku_queries,
    queries_used,
    summarise,
    summarise_calls,
    text_similarity,
)


def run(ranked=(), sent=("a",), haiku=("a",), answer=None, status="ok") -> dict:
    return {
        "status": status,
        "haiku_queries": list(haiku),
        "sent_queries": list(sent),
        "ranked": list(ranked),
        "answer": answer,
    }


def test_jaccard() -> None:
    assert jaccard({"a", "b"}, {"b", "c"}) == pytest.approx(1 / 3)
    assert jaccard({"a"}, {"a"}) == 1.0
    assert jaccard({"a"}, {"b"}) == 0.0
    assert jaccard(set(), set()) == 1.0


def test_queries_used_counts_only_haiku_queries_that_were_sent() -> None:
    assert queries_used(["h1", "h2", "h3"], ["builtin", "h1", "h3"]) == 2
    assert queries_used(["h1", "h1"], ["h1"]) == 1
    assert queries_used(["h1"], ["builtin"]) == 0


def test_text_similarity_of_long_texts() -> None:
    # With difflib's default autojunk, long similar texts score far too low.
    text = "The handler runs the enqueue in a worker thread. " * 20
    assert text_similarity(text, text) == 1.0
    assert text_similarity(text, text.replace("worker", "pool")) > 0.9


def test_pairs_set_and_order_are_separate_rates() -> None:
    runs = [run(["a", "b"]), run(["a", "b"]), run(["b", "a"])]

    result = summarise([({"a"}, runs)])

    assert result["pairs"] == 3
    assert result["identical_top10_set"] == {"count": 3, "of": 3, "rate": 1.0}
    assert result["identical_top10_order"]["count"] == 1
    assert result["top10_jaccard"]["mean"] == 1.0


def test_only_the_top_10_is_compared() -> None:
    first_ten = [str(n) for n in range(10)]
    runs = [run([*first_ten, "x"]), run([*first_ten, "y"])]

    assert summarise([(set(), runs)])["identical_top10_order"]["rate"] == 1.0


def test_recall_and_query_usage() -> None:
    runs = [
        run(["a"], sent=["builtin", "h1"], haiku=["h1", "h2"]),
        run(["a", "b"], sent=["builtin"], haiku=["h3", "h4"]),
    ]

    result = summarise([({"a", "b"}, runs)])

    assert result["recall_at_10"] == {"mean": 0.75, "min": 0.5, "max": 1.0, "count": 2}
    assert result["haiku_queries_used"] == {"count": 1, "of": 4, "rate": 0.25}
    assert result["runs_without_any_haiku_query"]["count"] == 1
    assert result["distinct_sent_query_sets"]["mean"] == 2


def test_query_sets_ignore_order() -> None:
    runs = [run(sent=["a", "b"]), run(sent=["b", "a"])]

    assert summarise([(set(), runs)])["distinct_sent_query_sets"]["mean"] == 1


def test_failed_runs_are_counted_but_not_measured() -> None:
    failed = run(["wrong"], sent=["x"], haiku=["x", "y"], answer="?", status="failed")
    runs = [run(["a"], answer="same"), failed, run(["a"], answer="same")]

    result = summarise([({"a"}, runs)])

    assert (result["runs_ok"], result["runs_failed"], result["pairs"]) == (2, 1, 1)
    assert result["identical_top10_set"]["rate"] == 1.0
    assert result["recall_at_10"] == {"mean": 1.0, "min": 1.0, "max": 1.0, "count": 2}
    assert result["haiku_queries_used"]["of"] == 2
    assert result["distinct_answers"]["mean"] == 1
    assert result["answer_similarity"]["count"] == 1


def test_runs_of_different_questions_are_never_compared() -> None:
    result = summarise(
        [({"a"}, [run(["a"]), run(["a"])]), ({"b"}, [run(["b"]), run(["b"])])]
    )

    assert result["pairs"] == 2
    assert result["identical_top10_order"]["rate"] == 1.0


@pytest.mark.parametrize("runs", [[], [run(["a"])], [run(status="failed")]])
def test_too_few_runs_give_no_value_instead_of_zero(runs) -> None:
    result = summarise([({"a"}, runs)])

    assert result["top10_jaccard"] is None
    assert result["identical_top10_set"] == {"count": 0, "of": 0, "rate": None}


def test_answer_metrics_are_absent_in_retrieval_only_mode() -> None:
    assert "distinct_answers" not in summarise([(set(), [run(), run()])])


def call(**changes) -> dict:
    return {
        "error": None,
        "attempts": 1,
        "seconds": 1.0,
        "input_tokens": 10,
        "output_tokens": 5,
        "cached_input_tokens": 0,
    } | changes


def test_summarise_calls_keeps_failures_visible() -> None:
    failed = {"error": "APIStatusError (HTTP 500)", "attempts": 3, "seconds": 9.0}

    result = summarise_calls([call(), call(seconds=3.0), failed])

    assert (result["calls_ok"], result["calls_failed"]) == (2, 1)
    assert result["latency_seconds"]["mean"] == 2.0
    assert result["input_tokens"] == 20
    assert result["api_attempts"] == 5


def test_unobserved_attempts_are_not_reported_as_a_number() -> None:
    assert summarise_calls([call(), call(attempts=None)])["api_attempts"] is None


@pytest.mark.parametrize(
    "reply",
    [
        '["one", " two ", ""]',
        '```json\n["one", "two"]\n```',
        "not json",
        '{"queries": ["one"]}',
    ],
)
def test_parsing_matches_production(monkeypatch, reply) -> None:
    # A question with no built-in intent words: Haiku's queries come first.
    monkeypatch.setattr(settings, "llm_stub_mode", False)
    monkeypatch.setattr(query_generator, "ask_llm", lambda query, fast: reply)

    parsed = parse_haiku_queries(reply)
    sent = query_generator.generate_queries("zebra stripes")

    assert sent == [*parsed, "zebra stripes"]
