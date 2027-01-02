## 2027-01-01 - Cache decoded audit snapshots

- Reuse two small audit snapshots by exact content across file blast radius queries. Each request still checks file access, index coverage and the Git revision.
