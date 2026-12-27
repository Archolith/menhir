## 2026-12-27 - Bound turn capture and preserve structured provenance (#1782, #1780)

- REST, internal callers and both graph writers accept prompts up to 48,000 characters while retaining the existing 8,000-character storage prefix and full prompt identity.
- Neo4j and FalkorDB validate path and label limits, scrub nested metadata values and enforce a 16 KiB UTF-8 budget before and after scrubbing. Unsafe keys and identifiers are rejected.
