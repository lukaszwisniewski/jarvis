# Known issues

These issues are known and not fixed yet.

- **Snippet nondeterminism:** the same queries can produce slightly different snippets after a process restart, because tie-breaking in `app/retrieval/snippets.py` depends on Python's set iteration order; rebuilding the 50 contexts from a consistency eval run in new processes moved snippet edges in 2 to 7 of them, depending on the process, and never changed the ranking.
- **Database entity:** the built-in query fallback can pick a verb such as "store" as the database entity.
- **Snippet truncation:** a snippet can cut off the key function needed to answer the question.
- **Empty model response:** when the model refuses and returns no content blocks, `ask_llm` raises an `IndexError` instead of handling it.
- **Test environment:** some tests read the local `.env`, so they can fail with developer-specific settings (they pass with the defaults).
