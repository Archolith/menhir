## 2026-12-26 - FalkorDB: counting on the default namespace no longer stops the database

- On FalkorDB, saving the counting place of the `default` namespace stored an empty key in a property that must be unique, which stopped the database server. Those messages now use a key that is never empty (#1787).
- The same happened for a namespace whose name begins or ends with a space, tab or line break. On FalkorDB, counting now skips messages in such a namespace. They are still stored.
- On FalkorDB, erasing in the `default` namespace now also resets the reading place of messages stored without a namespace.
- Neo4j was not affected.
