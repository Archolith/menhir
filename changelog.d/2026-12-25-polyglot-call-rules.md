## 2026-12-25 - Call links outside Python follow components, constructors, objects and written types (#1487, #1523)

- TypeScript and JavaScript: using a component in JSX, `new` and `super()` count as calls. Functions held in an object, class fields that hold a function, components wrapped in `memo` or `forwardRef`, constructors, abstract classes and interface methods are stored. A call through a value follows its written type, `new`, a declared return type or the object it was taken from.
- In three TypeScript projects, 76% to 93% of the real call links are now found, up from 57% to 59%, and functions that wrongly show no caller fell from between 43% and 44% to between 12% and 22%.
- Go: a call finds functions and methods in every file of a package, also through `package.Function()`, where one file per package worked before. In Caddy, 77% of the real call links are found, up from 49%, and none is wrong.
- Java and Kotlin: classes and functions of the same package are found without an import, and making an object is a call of its class, as with `new` in C++. Rust trait methods and Java constructors are stored.
- A variable's type counts only in the function that declares it, in all of these languages.
- A file outside Python can hold 200 functions in the graph, as a Python file can; the limit was 60.
- The scanner version is now 20, so each local project is rescanned once by the watcher or its next ingest. Remote clients must update: a server refuses a scan sent by an older scanner.
