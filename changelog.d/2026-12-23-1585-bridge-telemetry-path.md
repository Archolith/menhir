## 2026-12-23 - The stdio bridge writes telemetry to the file set in .env (#1585)

- `src/menhir/mcp/server.py`: `python -m menhir.mcp.server` read `.env` after its telemetry store had already chosen a file. With `MENHIR_STATE_DIR` or `MENHIR_MCP_TELEMETRY_DB` set only in `.env`, the bridge wrote to the default file under `~/.menhir`, where the server's retention and erasure do not look. `.env` is now read first. Rows already in the default file are not moved.
