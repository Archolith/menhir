## 2026-12-27 - FalkorDB writes are all or nothing

- In FalkorDB mode, a new todo, a new or registered work artifact, and the cleanup of a leftover duplicate memory are now saved completely or not at all, even if the write fails or the process stops part way.
- In FalkorDB mode, a duplicate memory whose processing finished is now treated as finished even when nothing is linked to it or a leftover processing status is still set, so it and the link to it are kept.
