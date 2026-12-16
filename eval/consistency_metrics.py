"""Consistency metrics: how much repeated runs of one question differ.

Pure functions, no I/O. A run is a dict with "status" ("ok" or "failed"),
"haiku_queries", "sent_queries", "ranked" (document ids) and "answer" (None in
retrieval-only mode). Failed runs are counted but never measured.

Runs are only compared with other runs of the same question. Three runs give
three pairs, five runs give ten.
"""

import json
from collections.abc import Callable
from difflib import SequenceMatcher
from itertools import combinations

from eval.metrics import recall_at_k

TOP_K = 10


def parse_haiku_queries(text: str) -> list[str]:
    """The queries in Haiku's raw reply, read like generate_queries() does.

    Production does not expose this list, so the parsing is repeated here; a
    unit test compares it with generate_queries().
    """
    cleaned = text.replace("```json", "").replace("```", "").strip()
    try:
        loaded = json.loads(cleaned)
    except json.JSONDecodeError:
        return []
    if not isinstance(loaded, list):
        return []
    return [str(item).strip() for item in loaded if str(item).strip()]


def queries_used(haiku: list[str], sent: list[str]) -> int:
    """How many of Haiku's queries reached retrieval; repeats count once."""
    return len(set(haiku) & set(sent))


def jaccard(a: set[str], b: set[str]) -> float:
    """Shared items / all items. Two empty sets are identical."""
    return len(a & b) / len(a | b) if a | b else 1.0


def text_similarity(a: str, b: str) -> float:
    # autojunk would ignore common characters in texts over 200 characters.
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


def spread(values: list[float]) -> dict | None:
    if not values:
        return None
    return {
        "mean": sum(values) / len(values),
        "min": min(values),
        "max": max(values),
        "count": len(values),
    }


def rate(count: int, total: int) -> dict:
    """A share that always shows its denominator; None if there is no data."""
    return {"count": count, "of": total, "rate": count / total if total else None}


def summarise(questions: list[tuple[set[str], list[dict]]]) -> dict:
    """Metrics over (relevant ids, runs) per question.

    Pass one question for its own row or all of them for the overall row.
    Overall values pool all runs and pairs, so each pair counts once.
    """
    groups = [
        (relevant, [r for r in runs if r["status"] == "ok"])
        for relevant, runs in questions
    ]
    ok = [run for _, runs in groups for run in runs]
    pairs = [pair for _, runs in groups for pair in combinations(runs, 2)]

    def top(run: dict) -> list[str]:
        return run["ranked"][:TOP_K]

    def over_pairs(measure: Callable[[dict, dict], float]) -> dict | None:
        return spread([measure(a, b) for a, b in pairs])

    generated = sum(len(r["haiku_queries"]) for r in ok)
    used = sum(queries_used(r["haiku_queries"], r["sent_queries"]) for r in ok)
    query_sets = [
        len({frozenset(r["sent_queries"]) for r in runs}) for _, runs in groups if runs
    ]

    summary = {
        "runs_ok": len(ok),
        "runs_failed": sum(len(runs) for _, runs in questions) - len(ok),
        "pairs": len(pairs),
        "haiku_queries_used": rate(used, generated),
        "runs_without_any_haiku_query": rate(
            sum(not queries_used(r["haiku_queries"], r["sent_queries"]) for r in ok),
            len(ok),
        ),
        "distinct_sent_query_sets": spread(query_sets),
        "top10_jaccard": over_pairs(lambda a, b: jaccard(set(top(a)), set(top(b)))),
        "identical_top10_set": rate(
            sum(set(top(a)) == set(top(b)) for a, b in pairs), len(pairs)
        ),
        "identical_top10_order": rate(
            sum(top(a) == top(b) for a, b in pairs), len(pairs)
        ),
        "recall_at_10": spread(
            [recall_at_k(r["ranked"], rel, TOP_K) for rel, runs in groups for r in runs]
        ),
    }
    if any(r["answer"] is not None for r in ok):
        summary["distinct_answers"] = spread(
            [len({r["answer"] for r in runs}) for _, runs in groups if runs]
        )
        summary["answer_similarity"] = over_pairs(
            lambda a, b: text_similarity(a["answer"], b["answer"])
        )
    return summary


def summarise_calls(calls: list[dict]) -> dict:
    """Latency, tokens and API attempts for a list of recorded LLM calls.

    Includes calls from failed runs, because they cost time and money too.
    Latency and tokens need a response, so they cover successful calls only.
    """
    ok = [c for c in calls if c["error"] is None]
    attempts = [c["attempts"] for c in calls]
    return {
        "calls": len(calls),
        "calls_ok": len(ok),
        "calls_failed": len(calls) - len(ok),
        "latency_seconds": spread([c["seconds"] for c in ok]),
        "input_tokens": sum(c["input_tokens"] for c in ok),
        "output_tokens": sum(c["output_tokens"] for c in ok),
        "cached_input_tokens": sum(c["cached_input_tokens"] for c in ok),
        # None means "not observed", which is different from no retries.
        "api_attempts": None if None in attempts else sum(attempts),
    }
