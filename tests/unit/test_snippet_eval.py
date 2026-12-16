import json

from eval.run_snippet_eval import (
    CASES_PATH,
    definition_source,
    format_table,
    run_case,
)

# The eval reads its files from git history. CI uses a shallow clone, so these
# tests pass the source in directly instead.
SOURCE = """\
import os


@first
@second(
    1,
)
def decorated():
    return "needle"


class Box:
    @property
    def size(self):
        return 1
"""


def test_definition_source_starts_at_the_first_decorator() -> None:
    assert definition_source(SOURCE, "decorated") == (
        '@first\n@second(\n    1,\n)\ndef decorated():\n    return "needle"'
    )
    assert definition_source(SOURCE, "Box.size") == (
        "    @property\n    def size(self):\n        return 1"
    )


def test_case_is_covered_only_by_the_complete_definition() -> None:
    case = {
        "id": "x",
        "path": "box.py",
        "definition": "decorated",
        "queries": ["needle"],
    }
    covered = run_case(case, SOURCE)
    # A body far longer than any snippet can never be covered.
    too_long = SOURCE.replace('    return "needle"', "    needle()\n" * 1000)
    uncovered = run_case(case, too_long)

    assert covered["covered"] is True
    assert uncovered["covered"] is False
    assert "covered: 1/2" in format_table([covered, uncovered])


def test_cases_file_is_frozen_and_complete() -> None:
    frozen = json.loads(CASES_PATH.read_text())

    assert len(frozen["commit"]) == 40  # a full commit ID, not a branch name
    assert 5 <= len(frozen["cases"]) <= 8
    for case in frozen["cases"]:
        assert case["queries"] and case["path"] and case["definition"]
