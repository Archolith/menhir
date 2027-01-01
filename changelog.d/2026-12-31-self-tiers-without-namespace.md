## 2026-12-31 - recall without a namespace labels your own entries (#1499)

- Recall without a namespace now labels the default silo's two user entries `anchored` and `inferred`, and drops an inferred fact that repeats an anchored one, as recall with `namespace=default` already did. Ranking does not change.
