## 2026-12-23 - Fix: a pinned client cannot delete, reset or promote another namespace by naming it (#1642, #1380)

- A client pinned to one namespace that named another namespace in `delete_namespace`, `reset_namespace` or `promote_namespace_scope` had the request rewritten to its own namespace, so it deleted, reset or promoted its own memories instead. The MCP tool and the internal backend route now refuse the request (MCP code `outside_namespace`, HTTP 403) before anything changes. Naming its own namespace, or none, still acts on the client's own namespace.
- Reads and writes that take a namespace as a filter keep forcing the pin as before. Unpinned clients are unchanged.
