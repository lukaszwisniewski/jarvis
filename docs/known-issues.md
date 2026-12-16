# Known issues

These issues are known and not fixed yet.

- **Database entity:** the built-in query fallback can pick a verb such as "store" as the database entity.
- **Snippet coverage:** a GitHub snippet can still miss the key function; the snippet eval covers 3 of 8 cases.
  - A definition longer than `github_snippet_max_chars` is cut to a window of lines (2 cases, including the Slack slash-command handler).
  - The keyword search can land in a neighbouring function, which is then returned instead of the key one (3 cases).
- **Less surrounding code:** a small matching definition is returned alone, without the code next to it that the earlier window included. In the offline retrieval eval, 5 of the 24 relevant GitHub snippets lost lines this way; for "Is stock released when an order is cancelled?" the snippet now has `reserve_stock` but not `release_stock`. Recall does not show this, because it only checks which files are found.
- **Test environment:** some tests read the local `.env`, so they can fail with developer-specific settings (they pass with the defaults).
