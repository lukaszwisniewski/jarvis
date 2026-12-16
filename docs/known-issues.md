# Known issues

These issues are known and not fixed yet.

- **Database entity:** the built-in query fallback can pick a verb such as "store" as the database entity.
- **Snippet coverage:** a GitHub snippet can still miss the key function; the snippet eval covers 3 of 8 cases.
  - A definition longer than `github_snippet_max_chars` is cut to a window of lines (2 cases, including the Slack slash-command handler).
  - The keyword search can land in a neighbouring function, so the snippet is built around that one instead of the key one (3 cases).
  - When a definition fits but the code next to it does not, the definition is returned alone, so nearby lines can be missing. This did not happen in the offline retrieval eval, whose files are small.
- **Test environment:** some tests read the local `.env`, so they can fail with developer-specific settings (they pass with the defaults).
