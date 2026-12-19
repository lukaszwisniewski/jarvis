"""The page URLs that Confluence results get, from API response to Slack link."""

import httpx
import pytest

from app.config import settings
from app.connectors.confluence import ConfluenceConnector
from app.retrieval.context_builder import build_context
from app.retrieval.providers.confluence_provider import ConfluenceProvider
from app.slack.source_links import build_sources_line

SITE = "https://acme.atlassian.net"
PATH = "/spaces/ENG/pages/7/Login+runbook"
PAGE_URL = f"{SITE}/wiki{PATH}"


@pytest.fixture
def search(monkeypatch):
    """Search against a response shaped like the real API's, without network."""
    monkeypatch.setattr(ConfluenceConnector, "CONFLUENCE_BASE_URL", SITE)
    monkeypatch.setattr(settings, "confluence_base_url", SITE)
    real_client = httpx.AsyncClient

    async def run(base: str | None, webui: str | None):
        def answer(request: httpx.Request) -> httpx.Response:
            if request.url.path != "/wiki/rest/api/search":
                return httpx.Response(200, json={"body": {"storage": {"value": "x"}}})
            page = {"id": "7", "title": "Login runbook", "_links": {"webui": webui}}
            # The base is sent once, next to "results", not inside the page.
            links = {"base": base} if base else {}
            return httpx.Response(
                200, json={"results": [{"content": page}], "_links": links}
            )

        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kwargs: real_client(
                transport=httpx.MockTransport(answer), **kwargs
            ),
        )
        return await ConfluenceProvider().search(["login runbook"])

    return run


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base, webui",
    [
        (f"{SITE}/wiki", PATH),  # what Confluence Cloud sends
        (f"{SITE}/wiki/", PATH),
        (f"{SITE}/wiki", PATH.lstrip("/")),
        (f"{SITE}/wiki", f"/wiki{PATH}"),
        (None, PATH),
        (None, f"/wiki{PATH}"),
    ],
)
async def test_page_url_has_wiki_exactly_once(search, base, webui) -> None:
    [result] = await search(base, webui)

    assert result.url == PAGE_URL


@pytest.mark.asyncio
async def test_base_from_the_api_is_preferred(search) -> None:
    [result] = await search("https://docs.acme.com/wiki", PATH)

    assert result.url == f"https://docs.acme.com/wiki{PATH}"


@pytest.mark.asyncio
async def test_no_url_without_a_page_path(search) -> None:
    [result] = await search(f"{SITE}/wiki", None)

    assert result.url is None


@pytest.mark.asyncio
async def test_fixed_url_is_linked_in_slack(search) -> None:
    context = build_context(await search(f"{SITE}/wiki", PATH))

    line = build_sources_line("See the Login runbook.", context)

    assert line == f"Sources: <{PAGE_URL}|Login runbook>"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base", ["https://evil.example/wiki", f"{SITE}.evil.example/wiki"]
)
async def test_page_on_another_host_is_not_linked(search, base) -> None:
    context = build_context(await search(base, PATH))

    assert f"URL: {base}{PATH}" in context
    assert build_sources_line("See the Login runbook.", context) == ""
