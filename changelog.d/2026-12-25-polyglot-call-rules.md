## 2026-12-25 - Call links outside Python follow components, constructors, objects and types (#1487)

- TypeScript and JavaScript: using a component in JSX, `new` and `super()` count as calls. Functions held in an object or a namespace, class fields that hold a function, components wrapped in `memo` or `forwardRef`, constructors, abstract classes and interface methods are stored. A call through a value follows its written type, `new`, a declared return type or the object it was taken from, over any number of steps.
- In three TypeScript projects, 76% to 93% of the real call links are now found, up from 55% to 59%, and none of the links is known to be wrong. Functions that wrongly show no caller fell from 44% to between 12% and 22%.
- A TypeScript or JavaScript method is never linked because it is the only one of that name in a file.
- Go: the methods of a type are found in every file of its package. In Caddy, 78% of the real call links are found, up from 73%.
- Java, Kotlin and C++: making an object is a call of its class. Java constructors, and the methods of Go interfaces and Rust traits, are stored.
- A file outside Python can hold 200 functions in the graph, as a Python file can; the limit was 60.
- The scanner version is now 21, so each local project is rescanned once by the watcher or its next ingest. Remote clients must update: a server refuses a scan sent by an older scanner.
