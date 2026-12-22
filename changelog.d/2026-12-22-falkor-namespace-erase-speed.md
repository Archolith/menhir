## 2026-12-22 - Make large namespace erases on FalkorDB about four times faster

- On FalkorDB, deleting a namespace of 10,000 nodes from a graph with as many other entities now takes about 4 seconds instead of 15 in our measurement. What is erased has not changed. A namespace of 20,000 nodes takes about 13 seconds, which is still over the database client's 5 second limit.
