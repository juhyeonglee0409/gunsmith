# Changelog

## 0.2.0a4 · Source snapshot · 2026-12-28

The [initial publication](https://github.com/juhyeonglee0409/gunsmith/tree/1d894ff6d6b8ed02bc680161f2d7b2126a9b286f)
covered source only.

- Lead with macOS on Apple silicon. Linux x86-64 is experimental.
- Demonstrate interruption during page 7 of a ten-page local catalog.
- Verify the result against expected IDs, request logs and durable records.
- Keep the standard library demo usable without installing the web extra.
- Preserve request budgets across recovery. Count transport observations
  separately for the current invocation.
- Require declared row identities even when the caller requests other fields.
- Release a pre-dispatch budget hold after a proven rollback. Retain it
  when the reservation committed or its outcome cannot be established.
- Use the observed outcome for positive spacing on ordinary sites when
  the connector has no reliable send notification.
- Offer the optional HTTP connector through the experimental web extra.
- Include the MIT license and the original source notices.
