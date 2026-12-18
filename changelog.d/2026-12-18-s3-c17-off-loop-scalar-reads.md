## 2026-12-18 - Fix: run the existing recall scalar reads off the event loop (S3 C17)

- Read the existing as-of fold and expiry verdict through worker threads so recall does not block the server loop on those synchronous reads.
- Preserve the same scope, time bounds, authoritative selection and fallback; this does not finish the C17 authority-policy work.

- Keep predecessor results visible in ordinary recall: a namespace and query text do not verify an independent query subject, and shared-source co-mentions do not prove exact predecessors. Additive scalar and history retrieval remain available.
- Keep counted lower bounds advisory even when special count wording is off.
