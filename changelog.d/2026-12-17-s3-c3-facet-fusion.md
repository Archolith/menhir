## 2026-12-17 - Fix: ground facet matches and preserve nonmatching scores (S3 C3)

- Scope labels alone no longer qualify candidates for the optional facet lane. Caller file context now uses the existing normalized anchor spelling.
- Apply fused scores to actual facet matches only. Keep original scores and score kinds for other candidates, and preserve search and facet provenance when pending evidence also contributes.
- Validate rank-fusion inputs, bound facet graph reads, reuse common active/shadow prefetch work, and report when the optional reader is unavailable.
