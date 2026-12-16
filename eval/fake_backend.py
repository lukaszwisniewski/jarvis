"""A fake GitHub / Jira / Confluence HTTP backend for offline evaluation.

The real connectors, providers and ranking code run unchanged. Only the HTTP
layer is replaced: every httpx.AsyncClient gets an httpx.MockTransport that
answers from the JSON corpus in eval/corpus/. Any URL the fake backend does
not know raises an error, so an eval run can never reach the real network.

Candidate selection stands in for the remote search engines. For GitHub it is
deliberately crude: a document matches when it contains at least one query
token, and matches are ordered by how many distinct query tokens they contain.

Jira and Confluence follow what the real APIs did when measured in December
2026 on a small Atlassian Cloud site:
- `text ~ "a b"` needs every word, in any order. It is not a phrase search and
  not an "any word" search. A few small words are ignored.
- `text ~ "a" OR text ~ "b"` needs one clause to match.
- Results are not ordered by relevance: Jira returned the newest issue first,
  Confluence sorted by page id. With a small limit, good matches can be cut.
Simplification: the real APIs also match word forms ("block" finds "blocking");
here words must be equal.

The eval therefore measures JARVIS's own query fallback, re-scoring,
normalisation, caps and ranking, not the quality of the real search engines.
"""

import base64
import contextlib
import json
import re
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

import httpx

from app.config import settings
from app.connectors.confluence import ConfluenceConnector
from app.connectors.jira import JiraConnector

CORPUS_DIR = Path(__file__).parent / "corpus"
GITHUB_API = "https://api.github.com"
JIRA_BASE_URL = "https://jira.example.test"
CONFLUENCE_BASE_URL = "https://wiki.example.test"


def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", text.lower()) if len(t) > 2}


def _rank(query: str, docs: list[dict], text_of, limit: int) -> list[dict]:
    """Return up to `limit` docs sharing tokens with the query, best first."""
    query_tokens = _tokens(query)
    scored = []
    for doc in docs:
        overlap = len(query_tokens & _tokens(text_of(doc)))
        if overlap:
            scored.append((overlap, doc))
    scored.sort(key=lambda pair: pair[0], reverse=True)  # stable for ties
    return [doc for _, doc in scored[:limit]]


# Small words that did not have to match in `text ~` on the real APIs ("the" is
# assumed: every document there had it). "how", "does" and "what" had to match.
_IGNORED_WORDS = {"and", "are", "for", "into", "that", "the", "this", "with"}

# One `text ~ "..."` clause; the text may contain escaped quotes.
_CLAUSE = r'text ~ "((?:[^"\\]|\\.)*)"'
_CLAUSES_RE = re.compile(rf"{_CLAUSE}(?: OR {_CLAUSE})*")
_PAGE_FILTER = ' AND type = "page"'


def _parse_clauses(expression: str) -> list[set[str]]:
    """Return the required words of each OR-ed `text ~ "..."` clause.

    Anything else fails loudly: a query the fake backend does not understand
    must not look like a search without results.
    """
    if not _CLAUSES_RE.fullmatch(expression):
        raise AssertionError(f"fake backend cannot parse the query: {expression}")
    texts = re.findall(_CLAUSE, expression)
    return [_tokens(re.sub(r"\\(.)", r"\1", t)) - _IGNORED_WORDS for t in texts]


def _parse_jql(jql: str) -> list[set[str]]:
    return _parse_clauses(jql)


def _parse_cql(cql: str) -> list[set[str]]:
    """Like _parse_jql, for `<clauses> AND type = "page"`."""
    if not cql.endswith(_PAGE_FILTER):
        raise AssertionError(f"fake backend expects a page filter: {cql}")
    text = cql.removesuffix(_PAGE_FILTER)
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1]
    elif len(re.findall(_CLAUSE, text)) > 1:
        # Without brackets the page filter would belong to the last clause only.
        raise AssertionError(f"fake backend expects brackets around OR: {cql}")
    return _parse_clauses(text)


def _limit(params: httpx.QueryParams, name: str) -> int:
    """The limit the connector asked for; there is no silent default."""
    if name not in params:
        raise AssertionError(f"fake backend expects the parameter {name}")
    return int(params[name])


def _match(clauses: list[set[str]], docs: list[dict], text_of) -> list[dict]:
    """Return the docs that contain every word of at least one clause."""
    return [
        doc
        for doc in docs
        if any(words and words <= _tokens(text_of(doc)) for words in clauses)
    ]


class FakeBackend:
    def __init__(self, corpus_dir: Path = CORPUS_DIR) -> None:
        self.github = json.loads((corpus_dir / "github.json").read_text())
        self.jira = json.loads((corpus_dir / "jira.json").read_text())
        self.confluence = json.loads((corpus_dir / "confluence.json").read_text())
        self.repo = self.github["repo"]
        self.requests: list[str] = []
        self.rejected: list[str] = []

        # Maps each URL a RetrievalResult can carry back to a golden-set id.
        self.url_to_id: dict[str, str] = {}
        for f in self.github["files"]:
            self.url_to_id[self._html_url(f["path"])] = f"github:{f['path']}"
        for issue in self.jira["issues"]:
            url = f"{JIRA_BASE_URL}/browse/{issue['key']}"
            self.url_to_id[url] = f"jira:{issue['key']}"
        for page in self.confluence["pages"]:
            url = f"{CONFLUENCE_BASE_URL}{self._webui(page['id'])}"
            self.url_to_id[url] = f"confluence:{page['id']}"

    def _html_url(self, path: str) -> str:
        return f"https://github.com/{self.repo}/blob/main/{path}"

    def _contents_url(self, path: str) -> str:
        return f"{GITHUB_API}/repos/{self.repo}/contents/{path}"

    @staticmethod
    def _webui(page_id: str) -> str:
        return f"/wiki/spaces/ENG/pages/{page_id}"

    def handle(self, request: httpx.Request) -> httpx.Response:
        try:
            return self._answer(request)
        except AssertionError as exc:
            self.rejected.append(str(exc))
            raise

    def _answer(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url.copy_with(query=None))
        params = request.url.params
        self.requests.append(url)

        if url == f"{GITHUB_API}/search/code":
            # Drop "repo:owner/name" qualifiers; they are not search text.
            text = " ".join(
                p for p in params.get("q", "").split() if not p.startswith("repo:")
            )
            files = _rank(
                text,
                self.github["files"],
                lambda f: f"{f['path']} {f['content']}",
                int(params.get("per_page", 15)),
            )
            items = [
                {
                    "path": f["path"],
                    "url": self._contents_url(f["path"]),
                    "html_url": self._html_url(f["path"]),
                }
                for f in files
            ]
            return httpx.Response(200, json={"total_count": len(items), "items": items})

        contents_prefix = f"{GITHUB_API}/repos/{self.repo}/contents/"
        if url.startswith(contents_prefix):
            path = unquote(url[len(contents_prefix) :])
            for f in self.github["files"]:
                if f["path"] == path:
                    encoded = base64.b64encode(f["content"].encode()).decode()
                    return httpx.Response(200, json={"content": encoded})
            return httpx.Response(404, json={})

        if url == f"{JIRA_BASE_URL}/rest/api/3/search/jql":
            issues = _match(
                _parse_jql(params.get("jql", "")),
                self.jira["issues"],
                lambda i: f"{i['summary']} {i['description']}",
            )
            # Newest first, like the real API; the key number stands for age.
            issues.sort(key=lambda i: int(i["key"].split("-")[1]), reverse=True)
            issues = issues[: _limit(params, "maxResults")]
            return httpx.Response(
                200,
                json={
                    "issues": [
                        {
                            "key": i["key"],
                            "fields": {
                                "summary": i["summary"],
                                "description": i["description"],
                                "status": {"name": i["status"]},
                                "assignee": None,
                                "comment": None,
                            },
                        }
                        for i in issues
                    ]
                },
            )

        if url == f"{CONFLUENCE_BASE_URL}/wiki/rest/api/search":
            pages = _match(
                _parse_cql(params.get("cql", "")),
                self.confluence["pages"],
                lambda p: f"{p['title']} {p['excerpt']} {p['body']}",
            )
            pages.sort(key=lambda p: p["id"], reverse=True)  # as the real API did
            pages = pages[: _limit(params, "limit")]
            results = [
                {
                    "content": {
                        "id": p["id"],
                        "title": p["title"],
                        "_links": {"webui": self._webui(p["id"])},
                        "space": {"name": self.confluence["space"]},
                        "version": {"number": 1},
                    },
                    "excerpt": p["excerpt"],
                }
                for p in pages
            ]
            return httpx.Response(200, json={"results": results})

        content_prefix = f"{CONFLUENCE_BASE_URL}/wiki/rest/api/content/"
        if url.startswith(content_prefix):
            page_id = url[len(content_prefix) :]
            for p in self.confluence["pages"]:
                if p["id"] == page_id:
                    return httpx.Response(
                        200, json={"body": {"storage": {"value": p["body"]}}}
                    )
            return httpx.Response(404, json={})

        # Fail loudly instead of silently returning nothing.
        raise AssertionError(f"fake backend received an unexpected URL: {url}")


@contextlib.contextmanager
def fake_search_backend(backend: FakeBackend | None = None) -> Iterator[FakeBackend]:
    """Route all connector HTTP traffic to a FakeBackend for the duration."""
    backend = backend or FakeBackend()
    transport = httpx.MockTransport(backend.handle)
    real_async_client = httpx.AsyncClient

    class _FakeAsyncClient(real_async_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    with contextlib.ExitStack() as stack:
        # Connectors look up httpx.AsyncClient at call time, so patching the
        # module attribute is enough to inject the mock transport everywhere.
        stack.enter_context(patch.object(httpx, "AsyncClient", _FakeAsyncClient))
        # Base URLs are class attributes read from settings at import time.
        stack.enter_context(patch.object(JiraConnector, "JIRA_BASE_URL", JIRA_BASE_URL))
        stack.enter_context(
            patch.object(
                ConfluenceConnector, "CONFLUENCE_BASE_URL", CONFLUENCE_BASE_URL
            )
        )
        stack.enter_context(patch.object(settings, "github_repos", [backend.repo]))
        stack.enter_context(patch.object(settings, "github_token", "eval-token"))
        # The corpus is served through code search only, not as an archive.
        stack.enter_context(patch.object(settings, "github_search_mode", "api"))
        # Stub mode makes query generation take its deterministic fallback,
        # so the eval is repeatable and needs no API key.
        stack.enter_context(patch.object(settings, "llm_stub_mode", True))
        yield backend
    # Providers catch the error of a single query and go on, so a rejected
    # request would otherwise only look like a search without results.
    if backend.rejected:
        raise AssertionError("; ".join(backend.rejected))
