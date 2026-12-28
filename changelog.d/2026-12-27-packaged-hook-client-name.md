## 2026-12-27 - Installed hooks work on FalkorDB servers with client restrictions (#1816, #1193)

- On FalkorDB with `MENHIR_BACKEND_URL` set and a static API key, adding any `MENHIR_CLIENT_NAMESPACES` or `MENHIR_CLIENT_TOOLS` entry made the server refuse the recall, post-compact and capture hooks of every client. The hooks now send `MENHIR_CLIENT_NAME` (default `claude-code`), so hooks with a pinned or known name work. Messages refused earlier were not stored and cannot be recovered.
- On Neo4j, the same name is sent when the hooks fall back to the server for recall.
- Before upgrading, if you listed `remote-api` in `MENHIR_KNOWN_CLIENTS` to get the hooks working, list the hooks' own name too, or they will be refused. Remove `remote-api` afterwards unless another unnamed client needs it.
- Before upgrading, if you pinned `remote-api` to a namespace for the hooks, pin the hooks' own name to it too. Otherwise they are refused, or read and write the default namespace.
- Servers without an API key now apply pins and tool lists to hooks by name. Hooks whose name is in `MENHIR_CLIENT_TOOLS` worked there before and are now refused, as they already were on servers with a key. Before upgrading, give them their own `MENHIR_CLIENT_NAME`, add it to `MENHIR_KNOWN_CLIENTS`, and pin it like the agent if the agent is pinned.
