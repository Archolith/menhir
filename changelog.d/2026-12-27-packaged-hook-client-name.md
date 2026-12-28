## 2026-12-27 - Installed hooks work on FalkorDB servers with client restrictions (#1816, #1193)

- On FalkorDB with `MENHIR_BACKEND_URL` set, adding any `MENHIR_CLIENT_NAMESPACES` or `MENHIR_CLIENT_TOOLS` entry made the server refuse the recall, post-compact and capture hooks of every client. The hooks now send `MENHIR_CLIENT_NAME` (default `claude-code`), so hooks with a pinned or known name work. Messages refused earlier were not stored and cannot be recovered.
- On Neo4j, the same name is sent when the hooks fall back to the server for recall.
- If you listed `remote-api` in `MENHIR_KNOWN_CLIENTS` to get the hooks working, list the hooks' own name instead and remove `remote-api`.
- The server still refuses hooks whose name is listed in `MENHIR_CLIENT_TOOLS`. Give them their own `MENHIR_CLIENT_NAME`, add it to `MENHIR_KNOWN_CLIENTS`, and pin it like the agent if the agent is pinned.
