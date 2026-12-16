"""What the user gets when an answer cannot be built, in a real Celery worker.

Also checks that posting a normal answer keeps its own retry policy.
"""

import logging
import uuid
from unittest.mock import patch

import httpx
import pytest
from celery.exceptions import Retry
from prometheus_client import REGISTRY

import app.workers.tasks as tasks
from app.llm.errors import EmptyModelResponse
from tests.integration.conftest import task_finished, wait_until
from tests.log_capture import RecordCollector

URL = "https://hooks.slack.com/commands/T000/B000/secret-token"
FAILURE_BODY = {
    "response_type": "ephemeral",
    "text": "Sorry, I couldn't answer this question right now. "
    "Please try again in a moment.",
}


def metrics() -> dict[str, float]:
    def value(name: str, **labels) -> float:
        return REGISTRY.get_sample_value(name, labels) or 0.0

    runs = "jarvis_task_duration_seconds_count"
    retries = "jarvis_task_retries_total"
    return {
        **{o: value(runs, mode="pipeline", outcome=o) for o in OUTCOMES},
        **{r: value(retries, reason=r) for r in REASONS},
    }


OUTCOMES = ("success", "retry", "failure")
REASONS = ("slack_5xx", "slack_timeout", "slack_network")


def run_task(fake_slack, *slack_outcomes) -> tuple[list, dict]:
    """Run one task to its end; return its log records and metric changes."""
    fake_slack.script(URL, *slack_outcomes)
    task_id = str(uuid.uuid4())
    collector = RecordCollector(with_correlation_filter=True)
    root = logging.getLogger()
    root.addHandler(collector)
    before = metrics()
    try:
        tasks.process_jarvis_query.apply_async(
            kwargs={"query": "q", "response_url": URL, "user_id": "U1"},
            task_id=task_id,
        )
        wait_until(lambda: task_finished(collector.records, task_id))
    finally:
        root.removeHandler(collector)
    assert fake_slack.scripts[URL] == [], "scripted responses not used"
    changes = {k: v - before[k] for k, v in metrics().items() if v != before[k]}
    return [r for r in collector.records if r.correlation_id == task_id], changes


@pytest.mark.parametrize(
    ("step", "error"),
    [
        ("_build_context", RuntimeError("secret detail")),
        # Not a Slack problem, so it must not be retried like one.
        ("_build_context", httpx.ReadTimeout("secret detail")),
        ("ask_llm", RuntimeError("secret detail")),
        ("ask_llm", EmptyModelResponse("secret detail")),
        ("format_response", RuntimeError("secret detail")),
    ],
)
def test_failed_answer_sends_one_failure_message(
    in_memory_celery, fake_slack, step, error
) -> None:
    with patch.object(tasks, step, side_effect=error):
        records, changes = run_task(fake_slack, 200)

    # The exact body, so no exception text can be in it.
    assert fake_slack.bodies == [FAILURE_BODY]
    assert changes == {"failure": 1}  # one run and no retries
    # Celery logs the failure with the correlation ID (checked in run_task).
    failed = [r for r in records if " raised " in r.getMessage()]
    assert len(failed) == 1
    assert failed[0].levelno == logging.ERROR


@pytest.mark.parametrize(
    ("slack_outcome", "logged"),
    [
        (503, "HTTPStatusError"),
        (404, "HTTPStatusError"),
        (httpx.ReadTimeout("slow"), "ReadTimeout"),
        (httpx.ConnectError("down"), "ConnectError"),
    ],
)
def test_failure_message_is_never_retried(
    in_memory_celery, fake_slack, slack_outcome, logged
) -> None:
    with patch.object(tasks, "ask_llm", side_effect=RuntimeError("no answer")):
        records, changes = run_task(fake_slack, slack_outcome)

    assert fake_slack.bodies == [FAILURE_BODY]
    assert changes == {"failure": 1}
    own = [r.getMessage() for r in records if r.name == "app.workers.tasks"]
    assert own == [f"could not post the failure message: {logged}"]
    # The task still fails with the original error, not the Slack one.
    (failed,) = [r for r in records if " raised " in r.getMessage()]
    assert "no answer" in failed.getMessage()


SLACK_PROBLEMS = [
    (503, "slack_5xx"),
    (httpx.ReadTimeout("slow"), "slack_timeout"),
    (httpx.ConnectError("down"), "slack_network"),
]


@pytest.mark.parametrize(("problem", "reason"), SLACK_PROBLEMS)
def test_posting_the_answer_is_retried_twice(
    in_memory_celery, fake_slack, problem, reason
) -> None:
    _, changes = run_task(fake_slack, problem, problem, problem)

    assert changes == {reason: 2, "retry": 2, "failure": 1}
    assert len(fake_slack.bodies) == 3
    # Always the answer, never the failure message.
    assert all("blocks" in body for body in fake_slack.bodies)


@pytest.mark.parametrize(("problem", "reason"), SLACK_PROBLEMS)
def test_a_retry_can_still_deliver_the_answer(
    in_memory_celery, fake_slack, problem, reason
) -> None:
    _, changes = run_task(fake_slack, problem, 200)

    assert changes == {reason: 1, "retry": 1, "success": 1}


def test_retry_limit_and_delay_are_unchanged() -> None:
    # The fake_slack fixture sets the delay to 0, so check the real one here.
    task = tasks.process_jarvis_query
    assert task.max_retries == 2

    error = httpx.ReadTimeout("slow")
    with patch.object(task, "retry", return_value=Retry()) as retry:
        tasks._retry(task, error, "slack_timeout")

    retry.assert_called_once_with(exc=error, countdown=5, throw=False)
