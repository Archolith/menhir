## 2026-12-23 - blank Views left behind by older erases

- A new command, `menhir erasure-blank-views [--apply] [--json]`, blanks the Views that erases done before this version retired but left with their text, including older versions linked to them by `SUPERSEDES`. It also clears leftover subject names and error text on View repair receipts.
- The command previews by default and prints only counts (and View uuids with `--json`). `--apply` blanks permanently and cannot be undone. An older version not linked to an erased View cannot be found.
- View repair receipts now record only an error type name or a short fixed word, not the exception message.
