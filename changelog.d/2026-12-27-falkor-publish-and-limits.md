## 2026-12-27 - Cancelling a FalkorDB publish, and write limits

- In FalkorDB, cancelling a memory publish while Menhir is still waiting to learn whether the
  write took effect now cancels the caller. It used to be reported as an "outcome unknown"
  error.
- In FalkorDB, deleting expired session memories or entities now runs under the same 30
  second write time limit as other guarded writes. A write stopped by the limit is undone in
  full and reported as an error. A write waiting behind a long one can use up its limit while
  it waits.
- In both FalkorDB and Neo4j, writes that refresh or replace the source history of stored facts
  now run under the same 30 second write time limit (on Neo4j, only when they are not part of a
  larger transaction).
