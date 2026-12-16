# Known issues

These issues are known and not fixed yet.

- **Database entity:** the built-in query fallback can pick a verb such as "store" as the database entity.
- **Snippet truncation:** a snippet can cut off the key function needed to answer the question.
- **Test environment:** some tests read the local `.env`, so they can fail with developer-specific settings (they pass with the defaults).
