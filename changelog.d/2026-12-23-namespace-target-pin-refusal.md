## 2026-12-23 - Fix: a pinned client cannot delete, reset or promote another namespace by naming it (#1642, #1380)

- `src/menhir/core/tenancy.py`: adds `NAMESPACE_TARGET_OPERATIONS` (`delete_namespace`, `reset_namespace`, `promote_namespace_scope`) and `namespace_target_refusal`, the one refusal both surfaces below use. `require_namespace_target` uses it too.
- `src/menhir/api/routes_handlers.py`: the internal backend route refused nothing here. It rewrote a pinned client's request to delete, reset or promote another namespace into a request on the client's own, which then ran. It now returns 403 before anything changes, and before the destructive-operation audit record. Naming its own namespace, or none, still acts on the client's own namespace, and filters still force the pin.
- `src/menhir/mcp/contracts_tool.py`: the same refusal for the `delete_namespace` MCP tool, as an `outside_namespace` error, also before the audit record. Unpinned clients are unchanged.
- `tests/test_namespace_target_pin_refusal.py`: new tests with a real pinned request session, covering both surfaces, the audit record and the unchanged filter behaviour.
- `tests/test_backend_build_ops.py`: the promote test that expected the old rewrite now expects the refusal.
