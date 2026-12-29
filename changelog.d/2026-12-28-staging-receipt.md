## 2026-12-28 - Report the archive staging result

- `src/menhir/cli/sync.py` confirms temporary storage and leaves graph state unchanged.
- `tests/snapshot/test_archive_staging_receipt.py` exercises plain sync through registered tools using in-process transport.
- `src/menhir/snapshot/upload_client.py` shares abort handling across interrupted transfers.
- `src/menhir/mcp/tools/ingest/observation_staging.py` keeps status, replay and abort decisions under the existing lock.
