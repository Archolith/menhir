## 2026-12-22 - Time limits on FalkorDB writes now take effect

- Menhir gives entity merges, unmerges and most View updates a 30-second limit. FalkorDB ignored it, so a slow one could hold up every other write. A write that passes its limit is now stopped and undone, and the operation reports an error. Undoing a very large write can itself take several seconds.
- The 30 seconds include time spent waiting for another write to finish. A merge, unmerge or View update that waits longer than that behind a very large erase can fail when the erase ends, instead of running then. It changes nothing and can be run again.
- A merge, unmerge or metric update stopped this way is closed as failed and releases its locks, so it does not block later work.
- Writes that set no limit, including erases, decay, session deletes and refreshes of a fact View's evidence, still run until they finish. The startup backfill of default values no longer sets a limit, so a large graph can always finish starting.
