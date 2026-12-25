## 2026-12-20 - Verify publication failure ordering on both graph backends

- Add statement-failure coverage for the publication fence, checking queue state, links, sequence allocation, and a successful retry. This does not change shared entity cleanup or claim full FalkorDBLite transaction rollback.
