## 2026-12-17 - S3 R6: Guard scalar authority and provenance reads

- Apply same-owner and erasure checks to scalar foundations and drill-down; omit an assertion that names a source unless that source's ownership can be verified.
- Use the same effective-time cutoff for drill-down totals and rows. Keep verified ended history without treating receipt time as effective time.
- Keep directly inspected Views distinct from Views eligible to lead recall; carry stored ownership into the internal authority metadata. Retiring one of a View's sources does not stop the View from leading recall.
- Keep suppression and contributor receipts read-only; withhold erased, quarantined, or pending evidence without changing scalar writers.
- Choose suppression anchors after effective-time and supersession filtering. Conflicting equal-time values or a selected anchor without verified source or erasure clearance leave suppression off for that slot.
- Count only verified contributors in synthetic expiry and as-of verdicts. When the bounded check cannot verify an exact total, return it as unavailable without a continuation cursor.
