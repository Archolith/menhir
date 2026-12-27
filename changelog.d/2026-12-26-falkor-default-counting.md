## 2026-12-26 - FalkorDB: counting on the default namespace no longer stops the database

- On FalkorDB, saving the counting place of the `default` namespace stored a blank key in a property that must be unique, which stopped the database server. Those messages now use a key that is never blank (#1787).
- On FalkorDB, erasing in the `default` namespace now also resets the reading place of messages stored without a namespace.
- Neo4j was not affected.
