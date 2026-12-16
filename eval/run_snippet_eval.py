"""Offline snippet evaluation: does a snippet contain the whole key definition?

Usage:
    poetry run python -m eval.run_snippet_eval

Each case in eval/snippet_cases.json names a file of this repository, search
queries and the function, method or class that a good snippet must contain.
Files are read from git at the commit fixed in the cases file, so later code
changes do not change the input. A case is covered when the snippet contains
the complete source of the definition, from its first decorator to its last
line. No network or API calls; results are printed, not saved.

The frozen commit must be in the local git history (not in a shallow clone).
"""

import ast
import asyncio
import json
import logging
import subprocess
import sys
from pathlib import Path

from app.connectors.github import GitHubConnector

CASES_PATH = Path(__file__).parent / "snippet_cases.json"
REPO_ROOT = Path(__file__).parent.parent


def read_source(commit: str, path: str) -> str:
    """Return a file's text as it was at the given commit."""
    return subprocess.run(
        ["git", "show", f"{commit}:{path}"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
    ).stdout.decode("utf-8")


def definition_source(source: str, name: str) -> str:
    """Return the complete source of "function", "Class" or "Class.method"."""
    node = ast.parse(source)
    for part in name.split("."):
        node = next(n for n in node.body if getattr(n, "name", None) == part)
    first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
    return "\n".join(source.split("\n")[first - 1 : node.end_lineno])


def run_case(case: dict, source: str) -> dict:
    expected = definition_source(source, case["definition"])
    snippet = asyncio.run(
        GitHubConnector().build_snippet(
            content=source, queries=case["queries"], path=case["path"]
        )
    )
    return {
        "id": case["id"],
        "definition": case["definition"],
        "definition_chars": len(expected),
        "covered": expected in snippet,
        "snippet_chars": len(snippet),
    }


def run_eval(cases_path: Path = CASES_PATH) -> list[dict]:
    frozen = json.loads(cases_path.read_text())
    return [
        run_case(case, read_source(frozen["commit"], case["path"]))
        for case in frozen["cases"]
    ]


def format_table(rows: list[dict]) -> str:
    header = (
        f"{'case':<6}{'definition':<32}{'def. chars':>10}{'covered':>9}{'snippet':>9}"
    )
    lines = [header, "-" * len(header)]
    for row in rows:
        lines.append(
            f"{row['id']:<6}{row['definition']:<32}{row['definition_chars']:>10}"
            f"{'yes' if row['covered'] else 'no':>9}{row['snippet_chars']:>9}"
        )
    covered = sum(row["covered"] for row in rows)
    total = sum(row["snippet_chars"] for row in rows)
    lines.append(f"\ncovered: {covered}/{len(rows)}, snippet characters: {total}")
    return "\n".join(lines)


def main() -> int:
    logging.basicConfig(level=logging.ERROR)
    print(format_table(run_eval()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
