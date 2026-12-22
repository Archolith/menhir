## 2026-12-22 - Make large namespace erases on FalkorDB much faster

- On FalkorDB, erasing a namespace of 5,000 nodes, including the counts that run before the delete, took about 1.3 seconds instead of 13 in our measurement. 10,000 nodes took about 4 seconds and 20,000 about 11. What is counted and erased has not changed.
