## 2026-12-28 - Verify source archive staging

- `docs/post-install.md` describes temporary storage and the meaning of a sealed upload.
- `tests/mcp/test_archive_receive_modes.py` checks that source archives stay unopened in every enabled mode and that disabling staging blocks further calls.
