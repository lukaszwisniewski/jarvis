import logging

import httpx

from app.config import settings
from app.connectors.atlassian_query import build_text_search
from app.connectors.http_retry import DEFAULT_TIMEOUT, request_with_retry

logger = logging.getLogger(__name__)


class ConfluenceConnector:
    CONFLUENCE_BASE_URL = settings.confluence_base_url.rstrip("/")

    async def search(
        self,
        query: str,
    ) -> list[dict]:

        if not self.CONFLUENCE_BASE_URL:
            return []

        text_search = build_text_search(query)
        if not text_search:
            return []

        url = f"{self.CONFLUENCE_BASE_URL}/wiki/rest/api/search"

        headers = {
            "Accept": "application/json",
        }

        params = {
            # The brackets make the page filter apply to every OR-ed word.
            "cql": f'({text_search}) AND type = "page"',
            "limit": settings.confluence_max_results,
            "expand": "content.space,content.version",
        }

        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:

            async def _fetch() -> httpx.Response:
                return await client.get(
                    url,
                    headers=headers,
                    auth=(
                        settings.jira_email,
                        settings.jira_token,
                    ),
                    params=params,
                )

            response = await request_with_retry(_fetch, source="confluence")
            response.raise_for_status()

            data = response.json()

        results = data.get("results", [])
        # Confluence sends the base of all page links once per response, not in
        # each page. Copy it next to "webui", so the provider can join the two.
        base = (data.get("_links") or {}).get("base")
        for result in results:
            links = (result.get("content") or {}).get("_links")
            if base and links:
                links.setdefault("base", base)
        logger.debug("confluence query '%s' returned %s results", query, len(results))
        return results

    async def get_page_content(self, page_id: str) -> str:
        """Fetch full Confluence page body in storage format."""
        if not self.CONFLUENCE_BASE_URL or not page_id:
            return ""

        url = f"{self.CONFLUENCE_BASE_URL}/wiki/rest/api/content/{page_id}"
        headers = {"Accept": "application/json"}
        params = {"expand": "body.storage"}

        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:

            async def _fetch() -> httpx.Response:
                return await client.get(
                    url,
                    headers=headers,
                    auth=(settings.jira_email, settings.jira_token),
                    params=params,
                )

            response = await request_with_retry(_fetch, source="confluence")
            response.raise_for_status()
            data = response.json()

        return data.get("body", {}).get("storage", {}).get("value", "")
