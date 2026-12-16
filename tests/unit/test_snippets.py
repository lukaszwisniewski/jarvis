import os
import subprocess
import sys

import pytest

from app.config import settings
from app.connectors.github import GitHubConnector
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


# --- Snippet boundaries -------------------------------------------------------
# Each file has "needle" exactly once, so the test decides where the density
# algorithm lands.

LIMIT = 2400


@pytest.fixture(autouse=True)
def default_limit(monkeypatch) -> None:
    # A developer's .env must not change these tests.
    monkeypatch.setattr(settings, "github_snippet_max_chars", LIMIT)


async def needle_snippet(
    content: str, path: str = "app/example.py", window: int = 500
) -> str:
    return await GitHubConnector().build_snippet(
        content=content, queries=["needle"], path=path, window=window
    )


async def selected_definition(content: str) -> str:
    """Return the definition that is selected, without any code next to it.

    With a window of 1 character the line window is only the matching line,
    so everything else in the snippet comes from the selected definition.
    """
    snippet = await needle_snippet(content, window=1)
    return snippet.removeprefix("...\n").removesuffix("\n...")


def filler(name: str, lines: int = 60) -> str:
    return f"def {name}():\n" + "    padding = 'padding'\n" * lines


@pytest.mark.asyncio
@pytest.mark.parametrize("keyword", ["def", "async def"])
async def test_function_is_included_whole_with_its_decorators(keyword) -> None:
    function = (
        "@first\n@second(\n    option=1,\n)\n"
        f"{keyword} target(value):\n"
        + "    step = value\n" * 80
        + "    return 'needle'"
    )
    assert 1000 < len(function) <= LIMIT

    content = f"{filler('a')}\n\n{function}\n\n\n{filler('b')}"

    assert await selected_definition(content) == function
    snippet = await needle_snippet(content)
    assert function in snippet
    assert_whole_lines(snippet, content)
    assert len(snippet) <= LIMIT


@pytest.mark.asyncio
async def test_small_definition_keeps_the_code_next_to_it() -> None:
    reserve = "def reserve_stock(items):\n    needle(items)"
    release = "def release_stock(order_id):\n    restock(order_id)"
    content = f"import redis\n\n\n{reserve}\n\n\n{release}\n"

    assert await selected_definition(content) == reserve
    assert await needle_snippet(content) == content


@pytest.mark.asyncio
async def test_definition_is_alone_when_the_code_next_to_it_does_not_fit(
    monkeypatch,
) -> None:
    function = "def target():\n    return 'needle'\n" + "    padding = 1\n" * 60
    function = function.rstrip("\n")
    content = f"{filler('a')}\n{function}\n\n{filler('b')}"

    both = await needle_snippet(content)
    assert function in both
    assert len(both) > len(function) + 400

    monkeypatch.setattr(settings, "github_snippet_max_chars", len(both))
    assert await needle_snippet(content) == both
    monkeypatch.setattr(settings, "github_snippet_max_chars", len(both) - 1)
    assert await needle_snippet(content) == function


@pytest.mark.asyncio
async def test_position_on_a_decorator_selects_its_function() -> None:
    function = "@needle\ndef target():\n    return 1"

    assert await selected_definition(f"import os\n\n{function}\n") == function


@pytest.mark.asyncio
async def test_method_is_selected_instead_of_its_class() -> None:
    method = "    @property\n    def target(self):\n        return 'needle'"
    content = (
        f"class Box:\n    size = 1\n\n{method}\n\n    def other(self):\n        pass\n"
    )

    assert await selected_definition(content) == method


@pytest.mark.asyncio
async def test_nested_function_selects_the_outer_method() -> None:
    method = (
        "    def outer(self):\n"
        "        def inner():\n"
        "            return 'needle'\n"
        "        return inner"
    )
    content = f"class Box:\n{method}\n\n    def other(self):\n        pass\n"

    assert await selected_definition(content) == method


@pytest.mark.asyncio
async def test_class_body_outside_methods_selects_the_class() -> None:
    box = (
        "@dataclass\nclass Box:\n    size = 'needle'\n\n"
        "    def area(self):\n        return 1"
    )

    content = f"import os\n\n\n{box}\n\n\n{filler('b')}"

    assert await selected_definition(content) == box


@pytest.mark.asyncio
async def test_definition_exactly_at_the_limit_is_whole_and_one_over_is_not(
    monkeypatch,
) -> None:
    function = filler("target") + "    return 'needle'"
    content = f"{filler('a')}\n{function}\n\n{filler('b')}"

    monkeypatch.setattr(settings, "github_snippet_max_chars", len(function))
    assert await needle_snippet(content) == function

    monkeypatch.setattr(settings, "github_snippet_max_chars", len(function) - 1)
    shorter = await needle_snippet(content)
    assert function not in shorter
    assert_whole_lines(shorter, content)
    assert len(shorter) < len(function)


def assert_whole_lines(snippet: str, content: str) -> None:
    """Every line of the snippet, except the "..." markers, is a line of the file."""
    lines = snippet.removeprefix("...\n").removesuffix("\n...").split("\n")
    assert "needle" in snippet
    assert set(lines) <= set(content.split("\n"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "content"),
    [
        (
            "too_long.py",
            filler("target", 100) + "    x = 'needle'\n" + "    y = 'padding'\n" * 100,
        ),
        (
            "syntax_error.py",
            filler("a") + "def broken(:\n    needle\n" + filler("b"),
        ),
        (
            "outside_definitions.py",
            filler("a") + "\nVALUE = 'needle'\n\n" + filler("b"),
        ),
        ("notes.md", "Some words here.\n" * 99 + "A needle.\n" + "More words.\n" * 99),
    ],
)
@pytest.mark.parametrize("limit", [LIMIT, 300])
async def test_fallback_is_whole_lines_within_the_limit(
    monkeypatch, path, content, limit
) -> None:
    monkeypatch.setattr(settings, "github_snippet_max_chars", limit)

    snippet = await needle_snippet(content, path)

    assert_whole_lines(snippet, content)
    assert len(snippet) <= limit
    assert snippet.startswith("...\n") and snippet.endswith("\n...")
    # The window is extended to whole lines, or trimmed if the limit is small.
    assert len(snippet) > (1000 if limit == LIMIT else 200)


@pytest.mark.asyncio
async def test_one_line_longer_than_the_limit_is_cut_around_the_match() -> None:
    snippet = await needle_snippet("x" * 5000 + " needle " + "y" * 5000, "data.json")

    assert "needle" in snippet
    assert len(snippet) <= LIMIT


@pytest.mark.asyncio
async def test_windows_line_endings_do_not_shift_the_definition() -> None:
    content = f"{filler('a')}\ndef target():\n    return 'needle'\n\n{filler('b')}"

    selected = await selected_definition(content.replace("\n", "\r\n"))

    assert selected.rstrip("\r") == "def target():\r\n    return 'needle'"


@pytest.mark.asyncio
async def test_empty_file_and_no_match_behave_as_before() -> None:
    content = "def first():\n    return 1\n" * 100

    assert await needle_snippet("") == ""
    no_match = await needle_snippet(content)
    assert no_match == content[:1000].rpartition("\n")[0]
