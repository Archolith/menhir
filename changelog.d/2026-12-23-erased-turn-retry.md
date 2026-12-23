## 2026-12-23 - A retried turn capture can no longer bring erased text back (ADR 0028)

- `src/menhir/infrastructure/base/graph_writes.py`: Once an erase has removed a captured turn, sending it again is refused, also after the erase has finished. While an erase is running, no turn is stored in that namespace.
- `src/menhir/api/server_support.py` and `src/menhir/core/backend_client.py`: `POST /api/turn-evidence` now answers 410 (`erased`, do not retry) for erased content, and keeps 503 with `Retry-After` (`erase_in_progress`) for a running erase. Before, both answered 503.
- A producer that sends neither `prompt_id` nor `turn_key` is also refused when it captures the same text again in the same session, source and directory.
- `src/menhir/infrastructure/falkor_publish.py`: On FalkorDB, captures that wait behind a publish can no longer stop that publish from checking whether it was committed after a dropped connection.
