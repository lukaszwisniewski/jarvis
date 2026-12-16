"""Optional consistency eval: ask the same question several times and compare.

Usage:
    EVAL_CONSISTENCY=1 poetry run python -m eval.run_consistency_eval
        [--questions K] [--runs N] [--retrieval-only] [--label NAME]
        [--output PATH] [--force] [--yes]

Each run generates queries with the real fast model, retrieves from the fake
backend and, unless --retrieval-only is set, asks the real synthesis model for
an answer. It makes real, paid API calls, so it only runs when
EVAL_CONSISTENCY=1 is set. It is never run in CI.

Search is simulated (see eval/fake_backend.py), so the differences measured
here come from JARVIS and the models, not from GitHub, Jira or Confluence.
"""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import anthropic

import app.llm.client as llm_client
from app.config import settings
from app.llm.client import ask_llm
from app.retrieval.context_builder import build_context
from app.retrieval.query_generator import generate_queries
from app.retrieval.retrieval_service import retrieve
from eval.consistency_metrics import (
    parse_haiku_queries,
    summarise,
    summarise_calls,
)
from eval.fake_backend import fake_search_backend

GOLDEN_PATH = Path(__file__).parent / "golden.json"
RESULTS_DIR = Path(__file__).parent / "results"

# USD per million tokens (input, output), read on 2026-12-16 from
# https://platform.claude.com/docs/en/about-claude/pricing
PRICES = {"claude-haiku-4-5": (1.0, 5.0), "claude-sonnet-5-5": (2.0, 10.0)}
# Rough tokens per call (input, output), rounded up from a live test. Only
# used for the estimate shown before the run.
EXPECTED_TOKENS = {"query_generation": (750, 100), "answer": (4000, 700)}


class Recorder:
    """Stands in for the Anthropic client and records every call.

    `client` is a normal client. If it was built with count_attempt as an HTTP
    request hook, SDK retries are counted too; otherwise attempts stay None.
    """

    def __init__(self, client=None) -> None:
        self.client = client
        self.messages = self  # so recorder.messages.create(...) works
        self.calls: list[dict] = []
        self._attempts = 0

    def count_attempt(self, request) -> None:
        self._attempts += 1

    def create(self, **kwargs):
        call = {"model": kwargs["model"], "error": None}
        self.calls.append(call)
        self._attempts = 0
        start = time.perf_counter()
        try:
            message = self.client.messages.create(**kwargs)
        except Exception as exc:
            call["error"] = describe_error(exc)
            raise
        finally:
            call["seconds"] = time.perf_counter() - start
            call["attempts"] = self._attempts or None
        usage = message.usage
        call["served_model"] = message.model
        call["stop_reason"] = message.stop_reason
        call["input_tokens"] = usage.input_tokens
        call["output_tokens"] = usage.output_tokens
        call["cached_input_tokens"] = usage.cache_read_input_tokens or 0
        call["text"] = "".join(getattr(b, "text", "") for b in message.content)
        return message


def build_recorder() -> Recorder:
    """Same client settings as app.llm.client, plus a hook that counts requests."""
    recorder = Recorder()
    recorder.client = anthropic.Anthropic(
        api_key=settings.anthropic_api_key,
        http_client=anthropic.DefaultHttpxClient(
            event_hooks={"request": [recorder.count_attempt]}
        ),
    )
    return recorder


def describe_error(exc: Exception) -> str:
    status = getattr(exc, "status_code", None)
    return type(exc).__name__ + (f" (HTTP {status})" if status else "")


def search(queries: list[str], scope: str | None = None) -> tuple[list[str], str]:
    """Run retrieve() on a fresh fake backend; return ranked ids and context."""
    with fake_search_backend() as backend:
        results = asyncio.run(retrieve(list(queries), scope=scope))
    ranked = [backend.url_to_id.get(r.url or "", f"unknown:{r.url}") for r in results]
    return ranked, build_context(results)


def control_check(questions: list[dict]) -> list[dict]:
    """Same queries twice must give the same documents in the same order.

    Returns the differences. Any difference would be blamed on the model
    later, so the eval must not continue with one.
    """
    differences = []
    for q in questions:
        with fake_search_backend():  # stub mode: fixed queries, no API call
            queries = generate_queries(q["question"])
        first, _ = search(queries, q.get("scope"))
        second, _ = search(queries, q.get("scope"))
        if first != second:
            differences.append(
                {
                    "id": q["id"],
                    "queries": queries,
                    "first": first,
                    "second": second,
                    "same_documents": set(first) == set(second),
                }
            )
    return differences


def run_once(question: dict, recorder: Recorder, retrieval_only: bool) -> dict:
    """One full run. An error is recorded in the result and not retried."""
    run = {
        "status": "failed",
        "error": None,
        "haiku_queries": [],
        "sent_queries": [],
        "ranked": [],
        "context_sha256": None,
        "answer": None,
        "calls": {},
    }
    step = "query_generation"

    def call_llm(function, *args, **kwargs):
        before = len(recorder.calls)
        try:
            return function(*args, **kwargs)
        finally:
            if len(recorder.calls) > before:
                run["calls"][step] = recorder.calls[-1]

    try:
        # Outside fake_search_backend(), so stub mode is off and this is the
        # production code path with a real API call.
        run["sent_queries"] = call_llm(generate_queries, question["question"])
        if step not in run["calls"]:
            raise RuntimeError("no API call was made")
        run["haiku_queries"] = parse_haiku_queries(run["calls"][step]["text"])

        step = "retrieval"
        run["ranked"], context = search(run["sent_queries"], question.get("scope"))
        run["context_sha256"] = hashlib.sha256(context.encode()).hexdigest()

        if not retrieval_only:
            step = "answer"
            run["answer"] = call_llm(
                ask_llm, query=question["question"], context=context
            )
            if step not in run["calls"]:
                raise RuntimeError("no API call was made")
        run["status"] = "ok"
    except Exception as exc:
        run["error"] = f"{step}: {describe_error(exc)}"
    return run


def estimate_cost(tokens: dict[str, tuple[int, int]]) -> float | None:
    """USD for {model: (input, output)}; None if a price is not known."""
    if any(model not in PRICES for model in tokens):
        return None
    return sum(
        (used_in * PRICES[model][0] + used_out * PRICES[model][1]) / 1_000_000
        for model, (used_in, used_out) in tokens.items()
    )


def planned_cost(runs: int, retrieval_only: bool) -> float | None:
    steps = {"query_generation": settings.anthropic_model_fast}
    if not retrieval_only:
        steps["answer"] = settings.anthropic_model_synthesis
    costs = [
        estimate_cost({model: tuple(runs * t for t in EXPECTED_TOKENS[step])})
        for step, model in steps.items()
    ]
    return None if None in costs else sum(costs)


def format_cost(cost: float | None) -> str:
    return "unknown (no price for this model)" if cost is None else f"${cost:.3f}"


def _git(*args: str) -> str | None:
    try:
        return subprocess.check_output(
            ["git", *args], text=True, cwd=Path(__file__).parent
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def build_report(args, questions: list[dict], runs: list[list[dict]]) -> dict:
    """`runs` may be shorter than `questions` while the eval is still going."""
    relevant = [set(q["relevant"]) for q in questions]
    calls: dict[str, list[dict]] = {}
    for run in (r for question_runs in runs for r in question_runs):
        for step, call in run["calls"].items():
            calls.setdefault(step, []).append(call)
    llm = {}
    for step, step_calls in calls.items():
        llm[step] = summarise_calls(step_calls)
        llm[step]["models_confirmed_by_api"] = sorted(
            {c["served_model"] for c in step_calls if c["error"] is None}
        )
        llm[step]["estimated_cost_usd"] = estimate_cost(
            {
                step_calls[0]["model"]: (
                    llm[step]["input_tokens"],
                    llm[step]["output_tokens"],
                )
            }
        )
    return {
        "metadata": {
            "label": args.label,
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "git_commit": _git("rev-parse", "HEAD"),
            "git_has_uncommitted_changes": bool(
                _git("status", "--porcelain", "--untracked-files=no")
            ),
            "mode": "retrieval-only" if args.retrieval_only else "full",
            "questions": len(questions),
            "runs_per_question": args.runs,
            "complete": len(runs) == len(questions),
            "models": {
                "query_generation": settings.anthropic_model_fast,
                "answer": settings.anthropic_model_synthesis,
            },
            "temperature": {
                "query_generation": "API default",
                "answer": "not sent (not supported by Claude Sonnet 5.5)",
            },
            "source_caps": settings.retrieval_source_caps,
            "control_check": "passed",
        },
        "overall": summarise(list(zip(relevant, runs))),
        "llm_calls": llm,
        "questions": [
            {
                "id": q["id"],
                "question": q["question"],
                "relevant": q["relevant"],
                "metrics": summarise([(set(q["relevant"]), question_runs)]),
                "runs": question_runs,
            }
            for q, question_runs in zip(questions, runs)
        ],
    }


def _number(value: dict | None) -> str:
    return "n/a" if value is None else f"{value['mean']:.2f}"


def _share(value: dict) -> str:
    return f"{value['count']}/{value['of']}"


def format_table(report: dict) -> str:
    """Counts are shown as x/y: y is queries, or pairs of successful runs."""
    with_answers = "distinct_answers" in report["overall"]
    header = (
        f"{'question':<9}{'ok/fail':>8}{'haiku used':>12}{'query sets':>11}"
        f"{'jaccard':>9}{'same set':>10}{'same order':>12}{'recall@10 (min-max)':>21}"
    )
    if with_answers:
        header += f"{'answers':>9}{'similarity':>12}"
    lines = [header, "-" * len(header)]
    rows = [(q["id"], q["metrics"]) for q in report["questions"]]
    for name, m in [*rows, ("overall", report["overall"])]:
        recall = m["recall_at_10"]
        recall_text = (
            f"{recall['mean']:.2f} ({recall['min']:.2f}-{recall['max']:.2f})"
            if recall
            else "n/a"
        )
        line = (
            f"{name:<9}{m['runs_ok']:>6}/{m['runs_failed']}"
            f"{_share(m['haiku_queries_used']):>12}"
            f"{_number(m['distinct_sent_query_sets']):>11}"
            f"{_number(m['top10_jaccard']):>9}"
            f"{_share(m['identical_top10_set']):>10}"
            f"{_share(m['identical_top10_order']):>12}{recall_text:>21}"
        )
        if with_answers:
            line += (
                f"{_number(m.get('distinct_answers')):>9}"
                f"{_number(m.get('answer_similarity')):>12}"
            )
        lines.append(line)
    return "\n".join(lines)


def format_calls(report: dict) -> str:
    lines = []
    for step, c in report["llm_calls"].items():
        latency = c["latency_seconds"]
        seconds = (
            f"{latency['mean']:.2f}s mean ({latency['min']:.2f}-{latency['max']:.2f})"
            if latency
            else "no latency data"
        )
        attempts = c["api_attempts"]
        tried = "not observed" if attempts is None else f"{attempts}"
        lines.append(
            f"{step}: {c['calls_ok']} ok, {c['calls_failed']} failed, "
            f"API attempts incl. retries: {tried}, {seconds}, "
            f"tokens in/out/cached: {c['input_tokens']}/{c['output_tokens']}/"
            f"{c['cached_input_tokens']}, "
            f"estimated cost {format_cost(c['estimated_cost_usd'])}, "
            f"model confirmed by the API: "
            f"{', '.join(c['models_confirmed_by_api']) or 'none'}"
        )
    return "\n".join(lines)


def _positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _label(text: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9._-]+", text):
        raise argparse.ArgumentTypeError("use only letters, digits, '.', '_' and '-'")
    return text


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--questions", type=_positive_int, default=10)
    parser.add_argument("--runs", type=_positive_int, default=5)
    parser.add_argument("--retrieval-only", action="store_true")
    parser.add_argument("--label", type=_label, default="baseline")
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--force", action="store_true", help="Overwrite the output.")
    parser.add_argument("--yes", action="store_true", help="Do not ask first.")
    args = parser.parse_args(argv)
    if args.output is None:
        args.output = RESULTS_DIR / f"consistency_{args.label}.json"
    return args


def _confirmed() -> bool:
    try:
        return input("Continue? [y/N] ").strip().lower() in {"y", "yes"}
    except EOFError:
        return False


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if os.environ.get("EVAL_CONSISTENCY") != "1":
        print(
            "Consistency eval is off. Set EVAL_CONSISTENCY=1 to run it "
            "(makes paid API calls)."
        )
        return 2
    if settings.llm_stub_mode or not settings.anthropic_api_key:
        print("Consistency eval needs ANTHROPIC_API_KEY and LLM_STUB_MODE=false.")
        return 2
    if args.output.exists() and not args.force:
        print(f"{args.output} already exists. Use --force or another --label.")
        return 2

    # Errors are stored per run; tracebacks would drown the table.
    logging.basicConfig(level=logging.CRITICAL)
    questions = json.loads(GOLDEN_PATH.read_text())["questions"][: args.questions]

    differences = control_check(questions)
    if differences:
        print("STOP: the same queries gave different results on the fake backend.")
        print(json.dumps(differences, indent=2))
        return 1
    print(
        f"Control check passed: {len(questions)} fixed query sets, each run twice, "
        "gave the same documents in the same order."
    )

    total_runs = len(questions) * args.runs
    planned = total_runs * (1 if args.retrieval_only else 2)
    print(
        f"Plan: {len(questions)} questions x {args.runs} runs = {planned} API calls "
        "(the SDK may retry failed ones). Estimated cost: "
        f"{format_cost(planned_cost(total_runs, args.retrieval_only))} "
        "(an estimate, not a billed amount)."
    )
    if not args.yes and not _confirmed():
        print("Cancelled; no API calls were made.")
        return 2

    recorder = build_recorder()
    runs: list[list[dict]] = []
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with patch.object(llm_client, "_get_client", lambda: recorder):
        for question in questions:
            runs.append(
                [
                    run_once(question, recorder, args.retrieval_only)
                    for _ in range(args.runs)
                ]
            )
            # Saved after every question, so a crash does not lose paid results.
            report = build_report(args, questions, runs)
            args.output.write_text(json.dumps(report, indent=2) + "\n")
            print(f"  {question['id']} done ({len(runs)}/{len(questions)})")

    print(f"\n{format_table(report)}\n\n{format_calls(report)}")
    failed = report["overall"]["runs_failed"]
    print(f"Failed runs: {failed} of {total_runs} (not included in the metrics)")
    for q in report["questions"]:
        for number, run in enumerate(q["runs"], start=1):
            if run["error"]:
                print(f"  {q['id']} run {number}: {run['error']}")
    print(f"Details written to {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
