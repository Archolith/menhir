## 2027-01-01 - A memory you removed with resolve_conflict stays removed (#1975, #1976)

- Consolidation no longer brings back a memory that `resolve_conflict` removed with `replace` or `discard_new`. Before, one from a recent session could return as a lasting memory, in recall again.
- A removed memory is no longer paired with a new, similar one. Before, the pair hid the live memory from recall, and the resolution that `list_conflicts` suggested removed it too. New memories are now compared with the live matches, and removed ones no longer push those down the ranking.
- When you mention something again after removing it, a new memory is stored. Before, the new text could be attached to the removed memory, where recall never shows it.
- `resolve_conflict` refuses a removed memory as `keep_uuid` or `remove_uuid`, and `replace` without `remove_uuid` no longer takes its text into the one you keep.
- Erasing a source no longer makes a removed memory active again when its text is put back.
- Conflicts stored before this version: if a live memory shares one with a removed memory, the conflict review frees it, first when the server starts, and it shows in recall again. The review needs a chat model set up. `keep_both` does the same at once without one. A memory that already came back is not removed again, because nothing marks it as unwanted now: remove it with `retire_memory` or `delete_memory`.
