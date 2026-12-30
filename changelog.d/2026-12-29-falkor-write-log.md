## 2026-12-29 - Embedded FalkorDB keeps acknowledged writes after a crash

The embedded FalkorDB store now writes an append-only log, the folder `<file>.aof` beside the `.rdb`, synced every second. After a process crash about the last second of writes can be lost, or more if the disk is slow; a power cut was not tested. A clean stop folds the log into the `.rdb` and removes the folder. To restore an older `.rdb` after a crash, start and stop Menhir once, then remove that folder if it is still there, because the log wins.
