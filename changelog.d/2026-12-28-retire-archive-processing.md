## 2026-12-28 - Retire server-side source archive processing

- `docs/post-install.md` directs remote indexing to local scans. Legacy source uploads remain staging-only in every enabled mode.
- `tests/mcp/test_archive_receive_modes.py` checks the staging boundary and runtime disablement with a real ZIP.
