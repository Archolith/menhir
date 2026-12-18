## 2026-12-17 - Fix: verify timeline visibility before returning records (S3 R5)

- Neo4j and Falkor timelines check episode, receipt and subject erasure before returning pages and anchors. Fact hydration rechecks episode and receipt visibility.
- Scoped subject threads require a verified same-silo link. Namespace-wide timelines still show otherwise eligible events; global subject browsing retains its existing scope behavior.
- Only eligible same-silo receipts can admit or mark an episode as retired. Multiple eligible receipts still produce one episode; the recorded-time cursor and fact-time fields are unchanged.
