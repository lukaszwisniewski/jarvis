from app.retrieval.query_generator import _extract_keywords

# More words mostly add common ones, which match almost everything.
MAX_KEYWORDS = 6


def build_text_search(query: str) -> str:
    """Build the text part of a JQL or CQL search: one OR-ed clause per keyword.

    `text ~ "a b c"` only finds documents that contain every word, so a whole
    question or a longer query usually found nothing. With OR, one shared word
    is enough to become a candidate, and the provider then scores the results.

    Returns "" if the query has no keywords; "" is not a valid search.
    """
    # dict.fromkeys removes duplicates and keeps the order.
    keywords = list(dict.fromkeys(_extract_keywords(query)))[:MAX_KEYWORDS]
    # Keywords have no quotes today; escaping keeps the query valid regardless.
    escaped = [keyword.replace('"', '\\"') for keyword in keywords]
    return " OR ".join(f'text ~ "{keyword}"' for keyword in escaped)
