import os
import subprocess
import sys

from app.retrieval.snippets import extract_density_snippet

# Five keywords, each alone in its own region: every position is a tie.
TIED_WORDS = ["alpha", "bravo", "charlie", "delta", "echo"]
TIED_CONTENT = ("." * 200).join(["", *TIED_WORDS, ""])


def tied_snippet() -> str:
    snippet, _, _, _ = extract_density_snippet(
        content=TIED_CONTENT, queries=TIED_WORDS[::-1], window=50, fallback_length=100
    )
    return snippet


def test_earliest_position_wins_a_tie() -> None:
    _, position, count, _ = extract_density_snippet(
        content=TIED_CONTENT, queries=TIED_WORDS[::-1], window=50, fallback_length=100
    )

    assert position == TIED_CONTENT.index("alpha")
    assert count == 1


def test_snippet_is_the_same_in_every_process() -> None:
    # Python randomises the order of string sets per process, so this can only
    # be checked in new processes with different hash seeds.
    code = "from tests.unit.test_snippets import tied_snippet; print(tied_snippet())"
    outputs = {
        subprocess.run(
            [sys.executable, "-c", code],
            env={**os.environ, "PYTHONHASHSEED": str(seed)},
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        for seed in range(6)
    }

    assert outputs == {tied_snippet() + "\n"}
