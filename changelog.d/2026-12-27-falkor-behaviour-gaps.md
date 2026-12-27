## 2026-12-27 - Opening and closing the graph store on FalkorDB (#1319, #1496, #1498)

- In FalkorDB mode, opening the graph store with a database, user, password or any extra argument now raises an error naming them instead of ignoring them.
- Opening the graph store without settings or a full set of connection arguments now raises a clear error naming the missing ones instead of an AttributeError.
- Commands that will not retry (serve preflight, beacon, artifacts, turn capture, explorer and hooks) release the FalkorDB lock and server even when the final save fails; server startup, hooks and turn capture also release it when setup fails after the store was opened. The save error is still raised or logged.
- Normal server shutdown releases the FalkorDB lock and server too, even when the final save fails.
- The saga and erasure-backfill commands release the graph store when they finish.
- Closing the graph store now really stops the FalkorDB server, which used to keep running when other connections were open.
