## 2026-12-18 - Withhold unavailable startup memories (S3 R4)

- Bootstrap pin contents, counts and receipt versions use the same current eligibility rules. Pins and recent startup memories omit withheld or not-yet-effective rows before ranking. An erased same-silo queue episode also withholds its resolved copy.
- Scoped MCP startup context no longer reuses a search hit when its UUID readback yields no row. Unscoped lookup and bootstrap snapshot semantics are unchanged.
