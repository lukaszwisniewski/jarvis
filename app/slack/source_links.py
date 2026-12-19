"""The "Sources" line under an answer: links to the results the answer mentions."""

import re
from urllib.parse import urlparse

from app.config import settings
from app.retrieval.models import RetrievalResult

MAX_SOURCE_LINKS = 5
MIN_TITLE_CHARS = 4

# One result as written by build_context(). A URL counts only directly before the
# "Relevance:" line that ends the result, so a URL inside a snippet is ignored.
# "<", ">" and "|" in a URL would break the Slack link.
_RESULT_RE = re.compile(
    r"^\[(GITHUB|JIRA|CONFLUENCE)\]\n"
    r"Title: ([^\n]*)\n"
    r"Snippet: (.*?)"
    r"(?:\nURL: (https?://[^\s<>|]+))?"
    r"\nRelevance: [^\n]*"
    r"(?=\n\[(?:GITHUB|JIRA|CONFLUENCE)\]\nTitle: |\Z)",
    re.DOTALL | re.MULTILINE,
)


def _is_configured_source(source: str, url: str) -> bool:
    """True if the URL is on the site or in a repo that JARVIS searches.

    Snippets are untrusted: a ticket or file can contain text that looks like
    another result. This keeps such text from adding a link to another site.
    """
    try:
        parsed = urlparse(url)
    except ValueError:  # e.g. "https://[x"; it must not stop the answer
        return False
    if source == "github":
        repos = {
            repo.lower()
            for repo in (
                *settings.github_repos,
                *settings.github_cf_repos,
                *settings.github_py_repos,
            )
        }
        repo = "/".join(parsed.path.split("/")[1:3]).lower()
        # Without configured repos, JARVIS searches all of GitHub.
        return parsed.netloc == "github.com" and (not repos or repo in repos)
    base = settings.jira_base_url if source == "jira" else settings.confluence_base_url
    return bool(base) and parsed.netloc == urlparse(base).netloc


def results_from_context(context: str) -> list[RetrievalResult]:
    """Read the results back from the context string; the reverse of build_context()."""
    results = []
    for match in _RESULT_RE.finditer(context):
        source, title, snippet, url = match.groups()
        source = source.lower()
        if url and not _is_configured_source(source, url):
            url = None
        results.append(
            RetrievalResult(source=source, title=title, snippet=snippet, url=url)
        )
    return results


def _label(result: RetrievalResult) -> str:
    """What the answer has to mention: file path, issue key or page title."""
    if result.source == "jira":
        # The title is the issue summary; the key is the end of the URL.
        return (result.url or "").rstrip("/").rsplit("/", 1)[-1]
    return result.title.strip()


def _first_mention(answer: str, result: RetrievalResult) -> int | None:
    """Position of the first mention of this result in the answer, if any."""
    label = _label(result)
    if not label:
        return None
    name = re.escape(label)
    if result.source == "github":
        # A dot may follow only as the end of a sentence, not as ".py.old".
        match = re.search(rf"(?<![\w./-]){name}(?![\w/-]|\.\w)", answer)
    elif result.source == "jira":
        match = re.search(rf"(?<!\w){name}(?!\w)", answer)
    elif len(label) >= MIN_TITLE_CHARS:
        match = re.search(rf"(?<!\w){name}(?!\w)", answer, re.IGNORECASE)
    else:
        match = None
    return match.start() if match else None


def cited_sources(answer: str, results: list[RetrievalResult]) -> list[tuple[str, str]]:
    """Return (url, label) for the results the answer mentions.

    In order of first mention, without duplicate URLs, at most MAX_SOURCE_LINKS.
    """
    mentions = []
    for result in results:
        position = _first_mention(answer, result) if result.url else None
        if position is not None:
            mentions.append((position, result.url, _label(result)))
    mentions.sort(key=lambda mention: mention[0])

    links: dict[str, str] = {}
    for _, url, label in mentions:
        links.setdefault(url, label)
    return list(links.items())[:MAX_SOURCE_LINKS]


def _slack_link(url: str, label: str) -> str:
    label = label.replace("|", "")
    label = label.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return f"<{url}|{label}>"


def build_sources_line(answer: str, context: str) -> str:
    """Return "Sources: <url|label> · ...", or "" if the answer mentions none."""
    links = cited_sources(answer, results_from_context(context))
    if not links:
        return ""
    return "Sources: " + " · ".join(_slack_link(url, label) for url, label in links)
