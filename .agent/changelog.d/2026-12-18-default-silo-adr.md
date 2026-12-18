## 2026-12-18 - ADR 0021 for the default silo

- `adr/0021-one-logical-default-silo.md` records the settled default-silo rule: the logical name stays `default`, storage moves to one stored spelling (an explicit empty string), reads match both spellings until cutover, identity and counting are fixed first (#1412, #1416, #1420), and public input does not change (#1401). The public blank-input rule and the remaining rollout stages are listed as open owner decisions.
