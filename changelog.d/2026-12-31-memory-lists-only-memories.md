## 2026-12-31 - memory lists show only memories (#898)

- The lists behind `memory://recent`, `memory://scope/{scope}` and `memory://type/{memory_type}` no longer include rows that are not memories: captured chat messages (and the copy Menhir makes of each), project-scan structure rows, and old raw-capture copies. They used to take up places in these lists, so a short list could show fewer real memories than it should. `memory://scope` also no longer lists the copy of a memory that was erased, the same as `memory://recent` already did. Nothing is deleted and recall is unchanged.
