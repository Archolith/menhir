## 2026-12-22 - Sending a namespace erase again continues the unfinished one

- If `delete_namespace` failed, send the same request again. Menhir now continues the unfinished erase instead of refusing. If that erase had already deleted the graph data, memories stored in the namespace since are erased too.
- When it cannot continue, `delete_namespace` returns an error with a `reason` (`erase_in_progress`, `other_erase_unfinished` or `erase_needs_operator`), the erase id and what to do (REST: 409, `code: "erase_refused"`). If the continued erase had already started, it may have deleted some of the data.
- An erase that cannot start (`prepare_failed`) is now the same error. `reset_namespace` and the phase-3 reset then purge no turn evidence.
- While a namespace erase is unfinished, deleting a single memory of that namespace is refused with `namespace_erase_unfinished`. Try again after the namespace erase has finished.
- A failed erase of a single memory no longer makes a later erase of its namespace stop and ask for an operator.
