## 2026-12-17 - S3 C10: make recall frontier coverage and fallback reliable

- Recall reports failed or partial frontier checks without dropping the fallback due to a telemetry error or attributing missing Entity provenance to scalar-lane results.
- Valid explicit cutoffs select the historical oracle lens when enabled. The existing world/knowledge bounds and visibility checks are unchanged.
- Reject invalid oracle rank weights and ignore malformed provenance rows without partially attaching their metadata.
