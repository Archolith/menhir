## 2026-12-24 - an erase also removes check notes, artifact evidence, read markers and merge rebinds

- A check note (the stored result of a stale-anchor verification, with its free-text notes) is erased with its memory by `delete_memory` or with its namespace by `delete_namespace`.
- An artifact's evidence note and reference are erased when the artifact's memory is erased with `delete_memory` on its id; evidence another memory also uses is kept. These artifact memories belong to no named namespace, so `delete_namespace` does not reach them.
- Read markers and merge rebind records (ids only, no text) are removed too: rebinds with the namespace and with erased typed assertions, read markers with the erased turn or episode.
- `delete_namespace` counts the check notes that carry the namespace, and the evidence and merge rebinds, in its preview, in `deleted` and against `max_nodes`, so a namespace just under the limit may now need a higher one. Older check notes written without a namespace are deleted with their memory but are not in the preview, in `deleted` or in `max_nodes`.
- Writing a check note is refused when an erase covers the memory or namespace: `erased` (REST 410) or, while the erase runs, `erase_in_progress` (REST 503).
