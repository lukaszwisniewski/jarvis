import json
import logging
import re

import anthropic

from app.config import settings
from app.llm.client import ask_llm
from app.llm.errors import EmptyModelResponse

logger = logging.getLogger(__name__)

# Built-in queries can replace the LLM's when Claude is unavailable or has no
# answer. Anything else, such as a missing API key, is a bug and propagates.
_FALLBACK_ERRORS = (
    EmptyModelResponse,
    anthropic.APIStatusError,
    anthropic.APIConnectionError,
    anthropic.APITimeoutError,
)


def _extract_keywords(query: str) -> list[str]:
    tokens = re.findall(r"[a-zA-Z0-9_]+", query.lower())
    stopwords = set(settings.retrieval_query_stopwords)
    return [token for token in tokens if len(token) > 2 and token not in stopwords]


def _deterministic_queries(query: str) -> list[str]:
    lowered = query.lower()
    tokens = set(re.findall(r"[a-zA-Z0-9_]+", lowered))
    keywords = _extract_keywords(query)
    endpoint_keywords = set(settings.retrieval_endpoint_intent_keywords)
    architecture_keywords = set(settings.retrieval_architecture_intent_keywords)
    table_keywords = set(settings.retrieval_table_intent_keywords)
    table_entity_excludes = set(settings.retrieval_table_entity_exclude_keywords)

    is_endpoint_query = any(token in tokens for token in endpoint_keywords)
    is_table_query = any(token in tokens for token in table_keywords)
    is_architecture_query = any(token in tokens for token in architecture_keywords)

    entities = [token for token in keywords if token not in table_entity_excludes]
    primary_entity = entities[0] if entities else "domain"

    base = [" ".join(keywords[:4]).strip()] if keywords else []
    if is_endpoint_query:
        base.extend(
            [
                "APIRouter",
                "@router.get @router.post @router.put @router.delete",
                "@app.get @app.post @app.put @app.delete",
            ]
        )
    if is_architecture_query:
        base.extend(
            [
                "README architecture process flow",
            ]
        )
    if is_table_query:
        base.extend(
            [
                f"SELECT FROM JOIN {primary_entity}",
                f"queryExecute FROM {primary_entity}",
                f"DAO {primary_entity} table",
                f"INSERT INTO UPDATE {primary_entity}",
            ]
        )

    cleaned = [item for item in base if item]
    deduped: list[str] = []
    for item in cleaned:
        if item not in deduped:
            deduped.append(item)
    return deduped[:5]


def _llm_queries(prompt: str) -> list[str]:
    """Ask the fast model for queries; [] means "use the built-in ones"."""
    try:
        response = ask_llm(query=prompt, fast=True)
    except _FALLBACK_ERRORS as exc:
        status = getattr(exc, "status_code", None)
        logger.warning(
            "query generation failed, using built-in queries only: %s%s",
            type(exc).__name__,
            f" (HTTP {status})" if status else "",
        )
        return []

    # DEBUG: contains text derived from the user's question.
    logger.debug(
        "raw llm query response: %s",
        response,
    )

    cleaned = response.replace("```json", "").replace("```", "").strip()
    try:
        loaded = json.loads(cleaned)
    except json.JSONDecodeError:
        logger.warning(
            "query generation JSON parse failed, using deterministic fallback"
        )
        return []
    if not isinstance(loaded, list):
        return []
    return [str(item).strip() for item in loaded if str(item).strip()]


def generate_queries(
    query: str,
) -> list[str]:

    prompt = f"""
Generate up to 5 short GitHub code search queries
for this engineering question.

Rules:
- focus on code terminology
- prefer nouns and technical terms
- avoid explanations
- each query should be short
- return JSON list only

Question:
{query}
"""

    llm_queries = _llm_queries(prompt)
    fallback_queries = _deterministic_queries(query)
    endpoint_keywords = set(settings.retrieval_endpoint_intent_keywords)
    architecture_keywords = set(settings.retrieval_architecture_intent_keywords)
    table_keywords = set(settings.retrieval_table_intent_keywords)

    lowered_query = query.lower()
    tokens = set(re.findall(r"[a-zA-Z0-9_]+", lowered_query))
    endpoint_intent = any(token in tokens for token in endpoint_keywords)
    architecture_intent = any(token in tokens for token in architecture_keywords)
    table_intent = any(token in tokens for token in table_keywords)

    # With an intent, a few built-in queries go first and the rest only fill
    # empty slots, so they cannot crowd out the LLM's queries.
    has_intent = endpoint_intent or architecture_intent or table_intent
    first = settings.retrieval_max_builtin_queries if has_intent else 0
    ordered_candidates = (
        fallback_queries[:first] + llm_queries + fallback_queries[first:]
    )

    combined: list[str] = []
    for candidate in ordered_candidates:
        if candidate and candidate not in combined:
            combined.append(candidate)

    if not combined:
        combined = fallback_queries or [query.strip()]

    return combined[:5]
