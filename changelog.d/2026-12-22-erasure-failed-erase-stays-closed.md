## 2026-12-22 - A failed erase keeps writes blocked and is retried

- If `erase_memory` or `delete_namespace` fails before the graph delete is done, writes that derive from stored memories in that namespace now stay blocked until the erase has finished. Before, some failures (for example during the graph delete) reopened the namespace with the erase half done.
- The caller gets `Erase <id> did not finish.` with the erase id, instead of the underlying error. The message says writes stay blocked only when they are blocked, and ends with `Menhir retries it automatically.` The HTTP API answers 500 with code `erasure_unfinished`.
- A retry of a namespace erase deletes only what the erase listed when it started. If the namespace holds anything else by then, the erase is set aside for review (`menhir saga list --state NEEDS_REVIEW`) instead of deleting it. Finish it with `menhir saga complete-erasure`, adding `--include-newer` to delete the newer memories too.
- The erase journal records the type of a failure only, not its message.
