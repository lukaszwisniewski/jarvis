import re
from bisect import bisect_left

# Slack rejects a message that breaks either limit.
MAX_SECTION_CHARS = 3000
MAX_BLOCKS = 50

FENCE = "```"
_CLOSE_FENCE = "\n" + FENCE
_REOPEN_FENCE = FENCE + "\n"

# From a line end: the next line is empty or has only spaces.
_BLANK_LINE_RE = re.compile(r"\n[ \t]*(?=\n)")

# Text that the mrkdwn conversion must not change: inline code, Markdown links,
# Slack links and plain URLs. "\0" is the placeholder used for them.
_KEEP_RE = re.compile(
    r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)"
    r"|\[[^\]]*\]\([^)]*\)"
    r"|<(?:https?:|mailto:|[@#!])[^<>]*>"
    r"|https?://[^\s<>*]+"
    r"|\0"
)
_BULLET_RE = re.compile(r"^( *)[-*] ")
# Closing "#" characters need a space before them, so "## C#" keeps its "#".
_HEADING_RE = re.compile(r"^ *#{1,6}(?= )(.*?)(?: +#+)?\s*$")
# No space directly inside the markers and no letter or digit directly outside,
# so "2 ** 3" and "x**2 + y**2" are not bold. "__text__" is left alone, because
# it is usually a Python name such as __init__.
_BOLD_RE = re.compile(
    r"(?<![^\W_])(?<!\*)\*\*(?![\s*])(.+?)(?<![\s*])\*\*(?!\*)(?![^\W_])"
)

SHORTENED_NOTE = "_This answer was shortened because it is too long for Slack._"


def _remove_code_languages(text: str) -> str:
    """Turn "```python" into "```"; Slack would show the hint as code."""
    parts = text.split(FENCE)
    # Fences open and close in turn, so every odd part is the inside of a block.
    for i in range(1, len(parts), 2):
        parts[i] = re.sub(r"\A[ \t]*[\w+#.-]+[ \t]*(?=\r?\n)", "", parts[i])
    return FENCE.join(parts)


def _line_to_mrkdwn(line: str, at_line_start: bool) -> str:
    """Convert one line outside fenced code; see _to_slack_mrkdwn."""
    # Take out what must not change, and put it back at the end.
    kept = [m.group() for m in _KEEP_RE.finditer(line)]
    line = _KEEP_RE.sub("\0", line)
    # A backtick that is still here is never closed: leave the rest alone.
    line, backtick, rest = line.partition("`")

    if at_line_start:
        line = _BULLET_RE.sub(r"\1• ", line)
    heading = _HEADING_RE.match(line) if at_line_start and not backtick else None
    if heading and heading[1]:
        # The whole title becomes bold, so bold inside it is not marked again.
        line = "*" + _BOLD_RE.sub(r"\1", heading[1].strip()) + "*"
    else:
        line = _BOLD_RE.sub(r"*\1*", line)

    originals = iter(kept)
    return re.sub("\0", lambda m: next(originals), line + backtick + rest)


def _to_slack_mrkdwn(text: str) -> str:
    """Convert Markdown bullets, headings and bold to Slack's mrkdwn.

    The model writes Markdown, but Slack shows "**text**" literally: bold has
    single asterisks there, and headings and list markers do not exist. Fenced
    code, inline code and links are not changed.
    """
    parts = text.split(FENCE)
    # Even parts are outside code. A block that is never closed is an odd part.
    for i in range(0, len(parts), 2):
        parts[i] = "\n".join(
            # The text right after a closing fence is not the start of a line.
            _line_to_mrkdwn(line, at_line_start=i == 0 or n > 0)
            for n, line in enumerate(parts[i].split("\n"))
        )
    return FENCE.join(parts)


def _find_cut(text: str, limit: int) -> int:
    """Best position to cut `text` so that the first part fits in `limit`."""
    text = text[: limit + len(FENCE)]  # nothing after this affects the cut
    fences = [m.start() for m in re.finditer(FENCE, text)]

    def in_code(pos: int) -> bool:
        return bisect_left(fences, pos) % 2 == 1  # fences before pos

    def leaves_content(pos: int) -> bool:
        # False for a cut that would leave only spaces or an empty code block.
        start = 0
        if in_code(pos):
            start = fences[bisect_left(fences, pos) - 1] + len(FENCE)
        return bool(text[start:pos].strip())

    window = text[: limit + 1]
    line_ends = [m.start() for m in re.finditer("\n", window)]
    outside_code = [pos for pos in line_ends if not in_code(pos)]
    blank_lines = [
        pos for pos in outside_code if _BLANK_LINE_RE.match(text, pos) is not None
    ]
    after_spaces = [m.end() for m in re.finditer(" ", text[:limit])]

    for positions in (blank_lines, outside_code, line_ends, after_spaces):
        for pos in reversed(positions):
            if leaves_content(pos):
                return pos

    # One very long word: cut anywhere, but never inside a fence.
    for fence in fences:
        if fence < limit < fence + len(FENCE):
            return fence
    return limit


def _split_text(text: str, limit: int = MAX_SECTION_CHARS) -> list[str]:
    """Split `text` into parts of at most `limit` characters.

    A code block that has to be split is closed at the end of one part and
    reopened in the next, so the fences in every part are balanced.
    """
    if text.count(FENCE) % 2:  # e.g. the model hit max_tokens inside a block
        text += _CLOSE_FENCE

    parts = []
    while len(text) > limit:
        cut = _find_cut(text, limit - len(_CLOSE_FENCE))
        part, text = text[:cut], text[cut:]
        if part.count(FENCE) % 2:
            part += _CLOSE_FENCE
            text = text.removeprefix("\n")
            # If only the closing fence is left, this part already has it.
            rest_is_fence = re.match(r"\s*" + FENCE, text)
            if rest_is_fence:
                text = text[rest_is_fence.end() :].lstrip("\n")
            else:
                text = _REOPEN_FENCE + text
        else:
            text = text.lstrip("\n")
        if part.strip():
            parts.append(part)
    if text.strip() or not parts:
        parts.append(text)
    return parts


def _query_text(query: str, user_id: str) -> str:
    prefix = f"*Query from <@{user_id}>:* "
    room = MAX_SECTION_CHARS - len(prefix)
    if len(query) <= room:
        return prefix + query
    short = query[: room - len("...") - len(_CLOSE_FENCE)] + "..."
    return prefix + short + (_CLOSE_FENCE if short.count(FENCE) % 2 else "")


def _section(text: str) -> dict:
    return {
        "type": "section",
        "text": {"type": "mrkdwn", "verbatim": True, "text": text},
    }


def format_response(
    query: str,
    answer: str,
    user_id: str,
) -> dict:
    """Format a Jarvis answer as a Slack Block Kit message.

    Block Kit is Slack's structured layout system — richer than plain text,
    supports markdown, dividers, and context footers. A long answer becomes
    several section blocks, so the message stays within Slack's limits.

    Args:
        query: The original question the user asked.
        answer: The LLM-generated answer.
        user_id: Slack user ID of the requesting user.

    Returns:
        A dict ready to POST to Slack's response_url.
    """
    before = [_section(_query_text(query, user_id)), {"type": "divider"}]
    after = [
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": ":robot_face: Jarvis — powered by Anthropic Claude",
                }
            ],
        },
    ]

    parts = _split_text(_to_slack_mrkdwn(_remove_code_languages(answer)))
    room = MAX_BLOCKS - len(before) - len(after)
    if len(parts) > room:
        parts = [*parts[: room - 1], SHORTENED_NOTE]

    return {
        "response_type": "ephemeral",
        "blocks": [*before, *(_section(part) for part in parts), *after],
    }
