## 2026-12-31 - Build context accepts recall limits (#720)

- `build_context` and `POST /api/context` now take an optional `limit`. It is how many memories recall may return before they are packed. It must be from 1 to 50. The token budget still applies.
- They also take an optional `counted_verdict_limit`, from 0 to 50. It caps counted answers so their places go to evidence.
- Values outside these ranges are refused. The REST route answers 422.
- When you leave both out, nothing changes.
