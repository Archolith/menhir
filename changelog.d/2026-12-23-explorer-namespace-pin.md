## 2026-12-23 - Fix: the Explorer refuses a client pinned to one namespace (#1562)

- `src/menhir/explorer/explorer_app_helpers.py`, `src/menhir/api/route_tools.py`: a client pinned by `MENHIR_CLIENT_NAMESPACES` now gets 403 on every Explorer data route, including the bench packet route. Explorer reads take no namespace, so such a client could read every namespace. This includes a client pinned to `default`; to declare a client without pinning it, use `MENHIR_KNOWN_CLIENTS`.
- Unchanged: unpinned clients, `/api` and MCP, and direct loopback requests to the Explorer (SSH tunnels included), where the server does not read client identity, so no pin applies.
- `tests/test_explorer_namespace_pin.py`: new tests through the real auth middleware and Explorer mount.
- `docs/security-posture.md`, `docs/runbooks/local-operator-hardening.md`: state both Explorer refusals and the loopback exception.
