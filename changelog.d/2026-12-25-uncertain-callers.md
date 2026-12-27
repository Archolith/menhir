## 2026-12-25 - blast_radius says when it can't tell who calls a function (#1487)

- For each changed Python function, `blast_radius` now says when its callers are not certain: how often the name is used in ways no call link shows, such as a call on an object of unknown type or a function passed to other code. Before, such a function looked as if nothing called it.
- It also lists the changed functions with no caller whose name nothing else in the Python code uses. They may be unused, or reached by a framework or a name built at run time.
- The counts are by name, so they can include another function with the same name. Other languages do not have them yet.
- The scanner version is now 18, so each local project is rescanned once by the watcher or its next ingest. Remote clients must update: a server refuses a scan sent by an older scanner.
