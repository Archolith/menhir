## 2026-12-30 - Tokenizer markers no longer break context, and the REST timeline labels retired memories

- A memory, to-do or note containing a tokenizer marker such as `<|endoftext|>` made `build_context` fail, and a pinned one made the session hook fail. The marker is now counted as ordinary text.
- `POST /api/recall/timeline` returned retired memories without saying so. Each entry now has a `retired` field, as the MCP tool already did.
