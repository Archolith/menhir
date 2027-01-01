## 2026-12-31 - Retired and replaced memories no longer make a memory look like a duplicate

- Menhir decides whether to keep a new memory for good partly by counting memories very similar to it. That count now leaves out memories that are retired, gone or replaced. Before, a memory whose only look-alikes were no longer in use could be set to expire instead of being kept.
- The same count decides when an old memory is compressed, so a unique memory is no longer compressed early for this reason.
- When the count can't be determined, a memory that was already set to expire is no longer deleted in that same run.
- Search results do not change.
