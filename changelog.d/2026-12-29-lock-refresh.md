## 2026-12-29 - Dependencies refreshed for 0.4

- `uv.lock` moves 75 packages to newer versions inside the limits already in `pyproject.toml`, among them FastAPI 0.168.4, Starlette 1.11.2, httpx 0.29.0, FastMCP 3.4.17, the OpenAI client 2.54.0 and the Neo4j driver 6.3.1. `backoff` is no longer installed.
- Only releases at least a week old were taken, except the Graphiti fork and `falkordblite`, which are pinned.
- `THIRD-PARTY-LICENSES.txt` and `sbom.json` are regenerated from the new lock. No dependency changed its licence.
