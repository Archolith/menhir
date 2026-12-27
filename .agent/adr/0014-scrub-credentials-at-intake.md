# ADR 0014 — Scrub Credentials at Intake

- **Status:** ACCEPTED (owner decisions 2026-11-09, #577). Shipped.
- **Date:** 2026-12-18
- **Deciders:** ctharvey
- **Related:** `docs/security-posture.md`, `docs/your-data.md`,
  `.agent/plans/menhir-577-secret-scrub-plan-2026-11-09.md`,
  `.agent/adr/0012-store-first-extract-later.md`

## Context

Before #577 nothing checked memory text for credentials. A key pasted into a write went to the
embedder and the extraction LLM at enrichment, sat in the graph and telemetry, and came back to any
client that could read the namespace. Because intake stores the raw episode first (ADR 0012), the
only place a credential can be stopped before it is stored is the intake boundary itself.

## Decision drivers

- A recognised credential must not reach durable storage, an embedder, an LLM or telemetry from a
  write path.
- Detection must run with no network calls and without logging the values it finds.
- Retries must stay idempotent after text is changed.
- Some deployments deliberately keep credentials in memory.

## Decision

1. **Scan at intake, not in the worker.** Episode, diff and user-statement text is scrubbed right
   after payload validation and before the idempotency digest, turn evidence, the pending episode,
   the queue, embedding and extraction. The digest is taken over the scrubbed text.
2. **Use `detect-secrets`** with the keyword, provider-key, JWT and private-key plugins and no
   entropy plugins. Multi-line PEM keys are matched whole.
3. **Policy `MENHIR_SECRET_POLICY`:** `redact` (default) replaces each value with
   `[REDACTED:<kind>]`; `refuse` rejects the write; `off` stores text as given. The episode records
   which kinds were redacted and how many, never the values.
4. **Scrub on the way out too.** Recall results, MCP and REST responses, the CLI hook and the
   explorer pass the same scan; if the scan fails, the output is withheld.
5. **Count, don't print, what is already stored.** `menhir secrets scan --namespace <ns>` reports
   counts by type and kind.

This is defence in depth, not a guarantee: a clean scan means nothing was recognised.

## Considered alternatives

### Scan in the queued worker

Rejected by the owner. The raw text would already sit in the queue node and telemetry.

### Hand-written patterns

Rejected. More code and more false positives than the library; gitleaks' rule list is the
fallback source.

### gitleaks or TruffleHog as a subprocess per write

Rejected. Too heavy per write, and TruffleHog's live-service checks break the no-network rule.

## Consequences

- A redacted write cannot be recovered; the original value is never stored.
- Unlabelled random tokens, unsupported formats and split or re-encoded values are missed.
- Facts and summaries the extraction LLM writes are not scrubbed at write time (it can restate a
  credential); the output scrub is the backstop. Text stored before #577 stays until scanned.

## Evidence in the repository

- `src/menhir/domain/secret_scrub.py` (`prepare_memory_text`)
- `src/menhir/services/ingest_intake.py` (scrub before the pending episode)
- `src/menhir/core/backend_scrub.py`, `src/menhir/api/scrub_route.py`
- `src/menhir/services/secret_scan.py`
- `tests/test_secret_scan.py`, `tests/test_payload_scrub.py`, `tests/test_backend_scrub.py`,
  `tests/test_api_response_scrub.py`, `tests/test_recall_secret_guard.py`

## Non-goals

This ADR does not add entropy detection, rewrite stored data in place, or scrub LLM-extracted
facts at write time.
