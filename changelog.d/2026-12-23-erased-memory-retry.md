## 2026-12-23 - A retried memory write can no longer bring erased text back (ADR 0028)

- `src/menhir/services/ingest_intake.py` and `src/menhir/infrastructure/episode_lifecycle_pending.py`: Every new episode now passes the erase check. Once an erase has removed a memory, repeating the call with the same `idempotency_key` is refused. While an erase is running, no memory is stored in that namespace, with or without a key. A repeated call is not answered "already stored" during an erase.
- `add_memory` and `add_memory_and_track` refuse with the code `erased` (do not retry; use a new key only if it should be stored again) or `erase_in_progress` (try the same call later). `POST /api/memory` answers 410 or 503 with `Retry-After`.
- `ingest_document` and `ingest_project` can store the same content again after an erase, under a derived key. During an erase they refuse with `erase_in_progress`; the document entity or project scan is still written. For a project, run it again with `force=True`.
- `integrations/hermes/menhir/__init__.py`: The Hermes plugin says when an approved memory was refused because it had been erased, instead of asking for the approval to be sent again.
- Not covered: `TEMPORAL` memories with `valid_at`. The added cost of the namespace fence lock has not been measured.
