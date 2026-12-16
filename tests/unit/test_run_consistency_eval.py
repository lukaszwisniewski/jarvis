"""The consistency eval script with a fake Claude. No network, no API key."""

import json
from types import SimpleNamespace

import anthropic
import httpx
import pytest

from app.config import settings
from eval import run_consistency_eval as script


class FakeClaude:
    """Replies to query generation and synthesis; can fail on chosen calls."""

    def __init__(self, fail_on=()) -> None:
        self.messages = self
        self.fail_on = fail_on
        self.models: list[str] = []

    def create(self, **kwargs):
        self.models.append(kwargs["model"])
        if len(self.models) in self.fail_on:
            raise RuntimeError("secret detail")
        fast = kwargs["model"] == settings.anthropic_model_fast
        text = '["stripe timeout", "payment retry"]' if fast else "The answer."
        return SimpleNamespace(
            model=f"{kwargs['model']}-served",
            stop_reason="end_turn",
            content=[SimpleNamespace(type="text", text=text)],
            usage=SimpleNamespace(
                input_tokens=100, output_tokens=10, cache_read_input_tokens=None
            ),
        )


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("EVAL_CONSISTENCY", "1")
    monkeypatch.setattr(settings, "llm_stub_mode", False)
    monkeypatch.setattr(settings, "anthropic_api_key", "test-key")

    def use(claude: FakeClaude) -> FakeClaude:
        monkeypatch.setattr(script, "build_recorder", lambda: script.Recorder(claude))
        return claude

    return use


def run_main(tmp_path, *args: str) -> tuple[int, dict]:
    output = tmp_path / "out.json"
    code = script.main(["--output", str(output), "--yes", *args])
    return code, json.loads(output.read_text()) if output.exists() else {}


def test_off_by_default(monkeypatch, tmp_path, capsys) -> None:
    monkeypatch.delenv("EVAL_CONSISTENCY", raising=False)

    assert run_main(tmp_path) == (2, {})
    assert "EVAL_CONSISTENCY=1" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("setting", "value"), [("anthropic_api_key", ""), ("llm_stub_mode", True)]
)
def test_needs_a_key_and_real_calls(
    enabled, monkeypatch, tmp_path, setting, value
) -> None:
    claude = enabled(FakeClaude())
    monkeypatch.setattr(settings, setting, value)

    assert run_main(tmp_path) == (2, {})
    assert claude.models == []


def test_full_run_records_what_is_needed_later(enabled, tmp_path, capsys) -> None:
    claude = enabled(FakeClaude())

    code, report = run_main(tmp_path, "--questions", "2", "--runs", "3")

    assert code == 0
    assert len(claude.models) == 12  # 2 questions x 3 runs x 2 calls
    first = report["questions"][0]["runs"][0]
    assert first["status"] == "ok"
    assert first["haiku_queries"] == ["stripe timeout", "payment retry"]
    assert first["sent_queries"][:2] == first["haiku_queries"]
    assert first["ranked"] and not any("unknown:" in d for d in first["ranked"])
    assert len(first["context_sha256"]) == 64
    assert first["answer"] == "The answer."
    assert report["metadata"]["complete"] is True
    assert report["overall"]["identical_top10_order"] == {
        "count": 6,
        "of": 6,
        "rate": 1.0,
    }
    assert report["llm_calls"]["query_generation"]["models_confirmed_by_api"] == [
        f"{settings.anthropic_model_fast}-served"
    ]
    printed = capsys.readouterr().out
    assert "Control check passed" in printed
    assert "= 12 API calls" in printed
    assert "an estimate, not a billed amount" in printed
    # This fake client cannot show retries, and the output says so.
    assert "API attempts incl. retries: not observed" in printed


def test_retrieval_only_makes_no_synthesis_calls(enabled, tmp_path) -> None:
    claude = enabled(FakeClaude())

    _, report = run_main(
        tmp_path, "--questions", "1", "--runs", "2", "--retrieval-only"
    )

    assert claude.models == [settings.anthropic_model_fast] * 2
    assert report["questions"][0]["runs"][0]["answer"] is None
    assert report["questions"][0]["runs"][0]["context_sha256"]
    assert "distinct_answers" not in report["overall"]


def test_a_failed_call_is_recorded_and_not_rerun(enabled, tmp_path, capsys) -> None:
    claude = enabled(FakeClaude(fail_on={2}))

    code, report = run_main(
        tmp_path, "--questions", "1", "--runs", "3", "--retrieval-only"
    )

    assert code == 0
    assert len(claude.models) == 3
    runs = report["questions"][0]["runs"]
    assert [r["status"] for r in runs] == ["ok", "failed", "ok"]
    assert runs[1]["error"] == "query_generation: RuntimeError"
    assert report["overall"]["pairs"] == 1
    assert "Failed runs: 1 of 3" in capsys.readouterr().out


def test_existing_output_needs_force(enabled, tmp_path) -> None:
    claude = enabled(FakeClaude())
    (tmp_path / "out.json").write_text('{"old": true}')
    small = ("--questions", "1", "--runs", "1", "--retrieval-only")

    assert run_main(tmp_path, *small) == (2, {"old": True})
    assert claude.models == []

    code, report = run_main(tmp_path, *small, "--force")
    assert code == 0
    assert "overall" in report


def test_nothing_is_called_without_confirmation(enabled, monkeypatch, tmp_path) -> None:
    claude = enabled(FakeClaude())
    monkeypatch.setattr("builtins.input", lambda prompt: "")

    assert script.main(["--output", str(tmp_path / "out.json")]) == 2
    assert claude.models == []


def test_stops_before_any_call_if_retrieval_is_not_repeatable(
    enabled, monkeypatch, tmp_path, capsys
) -> None:
    claude = enabled(FakeClaude())
    replies = iter([(["a", "b"], ""), (["b", "a"], "")])
    monkeypatch.setattr(script, "search", lambda queries, scope=None: next(replies))

    assert run_main(tmp_path, "--questions", "1") == (1, {})
    assert claude.models == []
    printed = capsys.readouterr().out
    assert "STOP" in printed
    assert '"same_documents": true' in printed


def test_a_run_without_a_real_call_fails(monkeypatch) -> None:
    # Stub mode would silently measure the built-in queries instead of Haiku.
    monkeypatch.setattr(settings, "llm_stub_mode", True)

    result = script.run_once(
        {"question": "How does login work?"}, script.Recorder(FakeClaude()), True
    )

    assert result["status"] == "failed"


def test_sdk_retries_are_counted(monkeypatch) -> None:
    replies = iter(
        [
            httpx.Response(529, headers={"retry-after-ms": "1"}, json={}),
            httpx.Response(
                200,
                json={
                    "id": "m",
                    "type": "message",
                    "role": "assistant",
                    "model": "served",
                    "content": [{"type": "text", "text": "hi"}],
                    "stop_reason": "end_turn",
                    "stop_sequence": None,
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                },
            ),
        ]
    )
    real_client = anthropic.DefaultHttpxClient
    monkeypatch.setattr(
        script.anthropic,
        "DefaultHttpxClient",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(lambda request: next(replies)), **kwargs
        ),
    )
    monkeypatch.setattr(settings, "anthropic_api_key", "test-key")
    recorder = script.build_recorder()

    recorder.messages.create(
        model="m", max_tokens=1, messages=[{"role": "user", "content": "x"}]
    )

    assert recorder.calls[0]["attempts"] == 2
    assert recorder.calls[0]["error"] is None
