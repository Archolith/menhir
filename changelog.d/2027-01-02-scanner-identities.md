## 2027-01-02 - Separate source declarations from graph identities

- Local ingest metadata adds `unique_symbol_paths` and `unique_endpoint_paths` alongside declaration counts. Repeated names in the same scope still share a graph path (#2057).
- The Python scanner reads MCP tool names from class attributes and ignores placeholder examples. Re-ingest to remove obsolete endpoints.
