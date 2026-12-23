## 2026-12-22 - Finishing an erase by hand says what it does

- An erase that the write fence refuses for tenancy, on its first attempt and before the fence closes, is now recorded as `FAILED` instead of staying unfinished. The same request can be sent again.
- The `menhir saga complete-erasure` dry run prints `newer_members`: memories stored after the erase that an earlier `--include-newer` run added to it. They will be deleted too.
- `menhir saga clear-review --to COMMITTED` on an erase replies with a warning: some text may remain, and writes open again.
- Messages about an unfinished erase now say that Menhir retries it automatically, that no restart is needed after attesting a killed process, and that writes may stay blocked until an operator finishes it.
- A namespace erase that could not list its members no longer says that nothing was deleted.
