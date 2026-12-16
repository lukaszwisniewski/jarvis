# Known issues

These issues are known and not fixed yet.

- **Database entity:** the built-in query fallback can pick a verb such as "store" as the database entity.
- **Snippet coverage:** a GitHub snippet can still miss the key function; the snippet eval covers 3 of 8 cases.
  - A definition longer than `github_snippet_max_chars` is cut to a window of lines (2 cases, including the Slack slash-command handler).
  - The keyword search can land in a neighbouring function, so the snippet is built around that one instead of the key one (3 cases).
  - When a definition fits but the code next to it does not, the definition is returned alone, so nearby lines can be missing. This did not happen in the offline retrieval eval, whose files are small.
- **Jira and Confluence candidates:** each search fetches at most `jira_max_results` or `confluence_max_results` results (default 20), and the APIs do not sort them by relevance (Jira returned the newest issues first, Confluence sorted by page id). If more documents than that share a keyword, the best match can still be cut before JARVIS scores it. The demo site is too small for this to happen with the default.
- **Confluence page choice:** only one Confluence page is kept per answer, and words in the title count most. For "Why does JARVIS use two models?", the "Design decisions" page has the answer and is now fetched, but "JARVIS architecture" scores higher (8.0 against 2.5) and is kept instead.
- **Confluence page downloads:** JARVIS downloads every page it finds, one after another, before scoring. In a small check on the demo site, raising the limit from 5 to 20 raised this from 5-6 to 8-10 pages per question. On a larger site it can be many more, so answers can take longer; a lower `confluence_max_results` reduces it.
- **Empty Confluence results:** the Confluence search API sometimes returned an empty list with HTTP 200 for a query that has matches (4 of 24 identical calls for two of the queries tested). JARVIS cannot tell this from a search without results.
- **Test environment:** some tests read the local `.env`, so they can fail with developer-specific settings (they pass with the defaults).
