import ast
import re
import warnings

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_DEFINITIONS = (*_FUNCTIONS, ast.ClassDef)
_LINE_BREAK_RE = re.compile(r"\r\n|\r|\n")  # the line breaks Python itself counts


def extract_keywords(queries: list[str]) -> set[str]:
    keywords: set[str] = set()
    for query in queries:
        for word in query.lower().split():
            if len(word) > 2:
                keywords.add(word)
                if word.endswith("s") and len(word) > 4:
                    keywords.add(word[:-1])
    return keywords


def extract_density_snippet(
    content: str,
    queries: list[str],
    window: int,
    fallback_length: int,
    max_occurrences_per_keyword: int = 5,
    prefix: str = "...\n",
    suffix: str = "\n...",
) -> tuple[str, int | None, int, int]:
    """Return a keyword-density snippet and diagnostic stats.

    Returns:
        snippet, best_pos, best_count, keyword_count
    """
    lowered = content.lower()
    keywords = extract_keywords(queries)

    if not keywords:
        fallback = content[:fallback_length]
        last_newline = fallback.rfind("\n")
        trimmed = fallback[:last_newline] if last_newline != -1 else fallback
        return trimmed, None, 0, 0

    candidate_positions: list[int] = []
    for word in keywords:
        start = 0
        for _ in range(max_occurrences_per_keyword):
            idx = lowered.find(word, start)
            if idx == -1:
                break
            candidate_positions.append(idx)
            start = idx + 1

    if not candidate_positions:
        fallback = content[:fallback_length]
        last_newline = fallback.rfind("\n")
        trimmed = fallback[:last_newline] if last_newline != -1 else fallback
        return trimmed, None, 0, len(keywords)

    # Set order differs between processes, so fix the order here. Earliest first
    # also means that the earliest position wins when counts are equal.
    candidate_positions.sort()
    best_pos = candidate_positions[0]
    best_count = 0

    for pos in candidate_positions:
        win_start = max(0, pos - window)
        win_end = min(len(lowered), pos + window)
        window_text = lowered[win_start:win_end]
        count = sum(1 for kw in keywords if kw in window_text)
        if count > best_count:
            best_count = count
            best_pos = pos

    start = max(0, best_pos - window)
    end = min(len(content), best_pos + window)
    snippet = content[start:end]
    if start > 0:
        snippet = prefix + snippet
    if end < len(content):
        snippet = snippet + suffix

    return snippet, best_pos, best_count, len(keywords)


def extract_anchor_snippet(
    content: str,
    anchors: list[str],
    window: int,
    max_length: int,
    prefix: str = "...\n",
    suffix: str = "\n...",
) -> str | None:
    """Return a snippet centered around the first matching anchor.

    Anchors are checked in order of priority. Matching is case-insensitive.
    """
    if not content or not anchors:
        return None

    lowered = content.lower()
    best_idx: int | None = None

    for anchor in anchors:
        needle = anchor.lower().strip()
        if not needle:
            continue
        idx = lowered.find(needle)
        if idx != -1:
            best_idx = idx
            break

    if best_idx is None:
        return None

    start = max(0, best_idx - window)
    end = min(len(content), best_idx + window)
    snippet = content[start:end]
    if start > 0:
        snippet = prefix + snippet
    if end < len(content):
        snippet = snippet + suffix

    return snippet[:max_length]


def extract_bounded_snippet(
    content: str,
    path: str,
    position: int,
    window: int,
    max_chars: int,
    prefix: str = "...\n",
    suffix: str = "\n...",
) -> str:
    """Return the code around a position, cut at line ends.

    The base is a window of whole lines. For a Python file it is extended to
    the whole function, method or class containing the position, so the snippet
    has both the complete definition and the code next to it. If both together
    are longer than max_chars, it is the definition alone; if that is too long
    as well, it is the window. The result, including the markers for left-out
    text, is never longer than max_chars.
    """

    def render(start: int, end: int) -> str:
        return (
            (prefix if start > 0 else "")
            + content[start:end]
            + (suffix if end < len(content) else "")
        )

    def fits(start: int, end: int) -> bool:
        return len(render(start, end)) <= max_chars

    start, end = _line_window(content, position, window)
    # Too long: drop whole lines, always from the side that reaches further
    # from the position, and never the line that holds the position.
    while not fits(start, end):
        next_start = content.find("\n", start, position) + 1
        previous_end = content.rfind("\n", position, end)
        if next_start and (position - start >= end - position or previous_end == -1):
            start = next_start
        elif previous_end != -1:
            end = previous_end
        else:
            # This one line is longer than the limit, so it has to be cut.
            room = max(0, max_chars - len(prefix) - len(suffix))
            start = max(start, min(position - room // 2, end - room))
            end = start + room
            break

    definition = None
    if path.lower().endswith(".py"):
        definition = _enclosing_definition(content, position)
    if definition:
        first, last = definition
        if fits(min(start, first), max(end, last)):
            return render(min(start, first), max(end, last))
        if last - first <= max_chars:
            return content[first:last]

    return render(start, end)


def _line_window(content: str, position: int, window: int) -> tuple[int, int]:
    """Return the start and end of a window extended to whole lines."""
    start = content.rfind("\n", 0, max(0, position - window)) + 1
    end = content.find("\n", min(len(content), position + window))
    return start, len(content) if end == -1 else end


def _first_line(node: ast.stmt) -> int:
    """First line of a definition, counting its decorators."""
    return min([node.lineno, *(d.lineno for d in node.decorator_list)])


def _enclosing_definition(content: str, position: int) -> tuple[int, int] | None:
    """Return the start and end of the definition containing the position, if any.

    A function or method wins over its class; a function nested in another
    function is part of its parent.
    """
    try:
        with warnings.catch_warnings():
            # Parsing may warn about the file's own code, e.g. a bad escape.
            warnings.simplefilter("ignore")
            tree = ast.parse(content)
    except (SyntaxError, ValueError, RecursionError):
        return None

    line_starts = [0, *(m.end() for m in _LINE_BREAK_RE.finditer(content))]
    line = sum(1 for start in line_starts if start <= position)

    def containing(body: list[ast.stmt]) -> ast.stmt | None:
        for node in body:
            if isinstance(node, _DEFINITIONS):
                if _first_line(node) <= line <= node.end_lineno:
                    return node
        return None

    top_level = node = containing(tree.body)
    while isinstance(node, ast.ClassDef):
        node = containing(node.body)
    found = node or top_level
    if found is None:
        return None

    start = line_starts[_first_line(found) - 1]
    end = line_starts[found.end_lineno] if found.end_lineno < len(line_starts) else None
    return start, start + len(content[start:end].rstrip("\r\n"))
