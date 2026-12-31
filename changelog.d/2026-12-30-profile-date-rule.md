## 2026-12-30 - Entity profile keeps a fact current until its future replacement, on every install

- The profile now uses the same date rule as recall. Before, it kept the old fact current only when
  Menhir had recorded why the fact ended, which needs `MENHIR_FACT_ENDED_BY=on` (off by default) and
  is never recorded on FalkorDB, so most installs showed the old fact as past straight away.
- Where that reason is not recorded, a fact that ends by itself on a later date also stays current
  until that date.
