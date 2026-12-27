## 2026-12-26 - Require an explicit permission tier for every backend operation (#1269)

- `routes_support_admin.py` rejects missing, overlapping or unknown tier assignments at startup and refuses unclassified operations at dispatch. All 112 existing operations retain their permissions.
- `memory_graph_adapter.py` points to the explicit read permission for structure queries.
- `test_api_tier_enforcement.py` checks tier coverage, invalid configurations and the nine operations added since the original proposal.
