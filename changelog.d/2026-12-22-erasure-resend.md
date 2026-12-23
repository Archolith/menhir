## 2026-12-22 - Sending a namespace erase again continues the unfinished one

- If `delete_namespace` failed, send the same request again. Menhir now continues the unfinished erase instead of refusing. If that erase had already deleted the graph data, memories stored in the namespace since are erased too.
- When it cannot continue, the reply has a new `reason` (`erase_in_progress`, `other_erase_unfinished` or `erase_needs_operator`), the erase id in `op_id` and a `message` saying what to do. `complete` is `false`. If the continued erase had already started, it may have deleted some of the data.
