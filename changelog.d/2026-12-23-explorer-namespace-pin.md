## 2026-12-23 - Fix: the Explorer refuses a client pinned to one namespace (#1562)

- `src/menhir/explorer/explorer_app_helpers.py`, `src/menhir/api/route_tools.py`: a client pinned by `MENHIR_CLIENT_NAMESPACES` now gets 403 on every Explorer data route, including the bench packet route. Explorer reads take no namespace, so such a client could read every namespace. The check runs for the whole router, so new routes are covered.
- Unchanged: unpinned clients, `/api` and MCP, and direct loopback requests to the Explorer, which need no credential and so carry no client identity to pin.
- `tests/test_explorer_namespace_pin.py`: new tests through the real auth middleware and router.
