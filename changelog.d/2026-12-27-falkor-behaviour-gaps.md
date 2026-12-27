## 2026-12-27 - FalkorDB behaviour gaps and todo provenance (#1319, #1496, #1498, #1518, #1519)

- In FalkorDB mode, opening the graph store with a database, user, password or any extra argument now raises an error naming them instead of ignoring them.
- Opening the graph store without settings or a full set of connection arguments now raises a clear error naming the missing ones instead of an AttributeError.
- A new todo reports an episode only when it was actually linked; `add_todo` says when the todo was saved but not linked because the episode was not found in this namespace.
- On Neo4j, a todo no longer links to an episode in another namespace.
- On Neo4j, blank todo text is refused, as on FalkorDB; `add_todo` refuses it before calling the backend.
- Commands that will not retry (serve preflight, beacon, artifacts, turn capture, explorer and hooks) release the FalkorDB lock and server even when the final save fails; server startup, hooks and turn capture also release it when setup fails after the store was opened. The save error is still raised or logged.
- On Neo4j, spaces around todo text are now trimmed.
- Normal server shutdown releases the FalkorDB lock and server too, even when the final save fails.
- The saga and erasure-backfill commands release the graph store when they finish.
- Closing the graph store now really stops the FalkorDB server, which used to keep running when other connections were open.
