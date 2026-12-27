## 2026-12-25 - more complete call links, and stale ones removed (#908, #1353)

- The Python call graph follows constructors, re-exports, `module.function()`, methods of base classes and calls on values with a known type. On Menhir's own source it finds 98% of the real call links, up from 65%; on code the rules were not written on, 95%, up from 50%. A call whose target is not certain still gets no link.
- Calls inside a nested function or class all count for the function around it. Before, one level was counted and deeper ones were lost.
- A scan removes call links it no longer finds, also in files that did not change. A scan that could not read every file, or left some out because of the file cap, removes nothing.
- A project that refers to another in two ways keeps both references, and a reference that is gone is removed.
- A file that cannot be read during a scan keeps its stored functions, and the next scan rewrites them.
- After a scanner update, a file left out by the file cap is rewritten when it comes back.
- The scanner version is now 17, so each local project is rescanned once by the watcher or its next ingest. Remote clients must update: a server refuses a scan sent by an older scanner.
