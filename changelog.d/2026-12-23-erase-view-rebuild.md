## 2026-12-23 - Value views are rebuilt just after an erase reopens writes

- When an erase removes a source of a value view, the view is rebuilt just after writes to the
  namespace open again, so it can be missing for a moment.
- If that rebuild fails, or another erase holds the namespace, a scheduled job repeats it, even when
  scalar processing is off.
