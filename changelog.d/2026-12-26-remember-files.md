## 2026-12-26 - A rescan reads only the files that changed, and local scans keep all files of a project (#1487)

- Menhir remembers what it read from each file of a project it scans on its own machine, so the watcher and `ingest_project` read only the files that changed since. A rescan of Linux takes 30 to 40 seconds after one edit, and a first scan 16 minutes. A rescan of Menhir itself takes 5 seconds instead of 60.
- The result is the same as that of a scan that reads everything. After an edit, the call links of other files are worked out again when they could have changed.
- A project keeps up to 100,000 files when Menhir scans it on its own machine, up from 10,000. The limit of 100,000 functions stays, so a project the size of Linux has every file and import, and the functions of part of them. A remote client still sends at most 5,000 files and 20,000 functions.
- A project of more than 10,000 files gets the rest of them at its next scan after an edit, or at once with `force=True`.
- The memory is one SQLite file per project folder in `scan-memory` under the state directory, readable by its owner only. It takes about 190 MB for Linux and 35 MB for Menhir. It empties itself when the scanner changes, and `force=True` empties it too. You can delete it at any time. See `docs/your-data.md`.
