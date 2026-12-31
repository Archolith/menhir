## 2026-12-30 - Tokenizer markers no longer break context, and the REST timeline labels retired memories

- A memory, to-do or note containing a tokenizer marker such as `<|endoftext|>` made `build_context` fail, and a pinned one made the session hook fail. The marker is now counted as ordinary text.
- `POST /api/recall/timeline` returned retired memories without saying so. Each entry now has a `retired` field, as the MCP tool already did.
- `build_context` merged memories whose wording was almost the same even when they stated different values, such as Tuesday and Thursday, and could keep only the older one. Memories that differ in a replaced word, a number (including its sign, currency mark or percent sign), a negation or a name are now both shown; copies that differ only in wording are still combined.
