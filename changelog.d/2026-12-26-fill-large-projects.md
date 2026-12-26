## 2026-12-26 - A large project fills in by itself (#1487)

- A project with more than 100,000 functions, or with folders chosen for it, no longer stays without the functions of its other folders. The server adds them in the background, some folders at a time: chosen folders first, then those with recent commits or uncommitted edits, then those that other code uses most.
- A query for functions that are not indexed yet says `NOT INDEXED YET` instead of finding none, and the server fills in that part next. This holds for `symbols`, `context` and `blast_radius`, which also counts the directly affected files whose calls it cannot show.
- `query_structure` names the folders that still miss functions until all are filled in.
- The fill goes on after a restart, makes way for any other scan of the project, and pauses while the computer is short of memory. `query_structure` says when it is paused.
- It is on by default. `MENHIR_STRUCTURE_FILL_ENABLED=false` switches it off; then `ingest_project(function_folders=[...])` keeps only the functions of the folders it names, as before.
- With the fill on, a new choice of folders keeps what was already filled in.
- A project that already has all its functions is not touched. A remote client's upload is not affected.
- Adding a folder to a large project no longer saves every folder that calls into it again.
- A scan that finds another scan of the same project under way now waits up to 30 seconds for what that one remembers, instead of reading every file again.
- A connected agent sees the changed description of `function_folders` after it reconnects.
