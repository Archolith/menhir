## 2026-12-22 - Make large namespace erases on FalkorDB much faster

- On FalkorDB, the delete of a namespace erase and the counts that run before it took about 1.3 seconds together for 5,000 episodes, instead of 13, in our measurement. For 10,000 episodes they took about 4 seconds. What is counted and erased has not changed.
