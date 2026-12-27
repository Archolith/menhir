## 2026-12-27 - To-dos behave the same on Neo4j and FalkorDB

- An empty or whitespace-only todo is refused on Neo4j, as it already was on FalkorDB, and
  spaces around the text are dropped. `add_todo` says the text is empty. Blank todos saved
  earlier are kept (#1517).
- On Neo4j, a new todo is no longer linked to a source memory in another namespace, as on
  FalkorDB. Links made earlier are kept (#1518).
- `add_todo` reports the source memory only when the link was made. When the id is unknown or
  belongs to another namespace, it says the source was not linked. The todo is still
  saved (#1519).
- Todo keyword search on FalkorDB skips the same common words as Neo4j. For example, a search
  containing "because" or "first" now also finds todos with those words, while "above" or
  "needs" in a longer search no longer finds todos on its own (#1518).
