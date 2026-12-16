# Known issues

These issues are known and not fixed yet.

- **Database entity:** the built-in query fallback can pick a verb such as "store" as the database entity.
- **Snippet coverage:** a GitHub snippet can still miss the key function; the snippet eval covers 3 of 8 cases.
  - A definition longer than `github_snippet_max_chars` is cut to a window of lines (2 cases, including the Slack slash-command handler).
  - The keyword search can land in a neighbouring function, so the snippet is built around that one instead of the key one (3 cases).
  - When a definition fits but the code next to it does not, the definition is returned alone, so nearby lines can be missing. This did not happen in the offline retrieval eval, whose files are small.
- **Jira and Confluence candidates:** each search returns at most 5 results, and the APIs do not sort them by relevance (Jira returned the newest issues first, Confluence sorted by page id). When many documents share a keyword, the best match can be cut before JARVIS scores it. For example, "Why does JARVIS use two models?" does not find the "Design decisions" page on the demo site.
- **Empty Confluence results:** the Confluence search API sometimes returned an empty list with HTTP 200 for a query that has matches (4 of 24 identical calls for two of the queries tested). JARVIS cannot tell this from a search without results.
- **Test environment:** some tests read the local `.env`, so they can fail with developer-specific settings (they pass with the defaults).
