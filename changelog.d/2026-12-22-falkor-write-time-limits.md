## 2026-12-22 - Time limits on FalkorDB writes now take effect

- Menhir gives some graph writes a time limit, such as 30 seconds for a merge or a decay delete. FalkorDB ignored those limits on writes, so a slow one could hold up every other write. A write that passes its limit is now stopped and undone, and the operation reports an error. Undoing a very large write can itself take several seconds.
- Writes that set no limit, including large erases, still run until they finish. The startup backfill of default values no longer sets a limit, so a large graph can always finish starting.
