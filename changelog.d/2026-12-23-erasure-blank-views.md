## 2026-12-23 - blank Views left behind by older erases

- A new command, `menhir erasure-blank-views [--apply] [--json]`, blanks the Views that erases done before this version retired but left with their text, including older versions linked to them by `SUPERSEDES`. It also clears leftover subject names and error text on View repair receipts.
- The command previews by default and prints only counts (and View uuids with `--json`). `--apply` blanks permanently and cannot be undone. It cannot find an older version that is not linked to an erased View, such as one that was already replaced before the erase by a View that is still in use.
- View repair receipts now record an error type name, a fixed message, or the missing field or View kind names, not the exception message.
