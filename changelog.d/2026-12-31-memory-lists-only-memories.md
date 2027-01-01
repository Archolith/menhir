## 2026-12-31 - memory lists show only memories (#898)

- `memory://recent` and `memory://scope/{scope}` no longer list captured chat messages or the copy Menhir makes of each. `memory://scope/{scope}` and `memory://type/{memory_type}` no longer list project-scan structure rows or old raw-capture copies, which `memory://recent` already left out. These rows used to take places in the lists, so a short list could show fewer real memories than it should. The recent memories shown at session start change the same way.
- `memory://scope/{scope}` no longer lists the copy of an erased memory, as `memory://recent` already did.
- Nothing is deleted, and recall is unchanged.
