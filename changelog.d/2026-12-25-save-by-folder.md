## 2026-12-25 - Large projects are saved folder by folder, and local scans keep more (#1487)

- A large scan is saved in steps, each its own transaction, so the graph database needs about the same memory at any project size. The first save of part of Linux (10,000 files, 100,000 functions) took 72 steps of at most 56 MB, on a Neo4j with a 384 MB heap. In one transaction, a made-up project of 40,000 functions took 1.5 GB.
- A save that is stopped continues at the next scan. Folders that are already saved and have not changed are skipped.
- While such a save is under way, `query_structure` says how many folders are still to come and does not call an empty answer complete. During a first save those folders have no functions or links yet. During an update they still show the previous scan.
- A project keeps up to 10,000 files and 100,000 functions when Menhir scans it on its own machine, up from 5,000 and 20,000. A remote client still sends at most 5,000 files and 20,000 functions, because an upload is limited to 32 MB.
- Scanning code other than Python needs much less memory: 404 MB instead of 3.6 GB for that part of Linux. The result is the same.
- A small project is saved in one transaction, as before.
- The scanner version is now 24, so each local project is rescanned once by the watcher or its next ingest. Remote clients must update: a server refuses a scan sent by an older scanner.
- Update all Menhir processes that share a graph together. An older process does not know the marks of a save that is under way.
