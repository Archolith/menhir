---
artifact_schema: 1
artifact_uuid: 7c2f2c28-b3be-4906-adc6-838721838165
artifact_type: investigation
artifact_status: COMPLETE
---

# Code graph accuracy outside Python

Last updated 2026-12-25.

Measured accuracy of the Tree-sitter scanner on TypeScript, Go and C. The
[code graph accuracy record](menhir-code-graph-accuracy-record.md) covers Python and the file and symbol
caps. Consumers: #1487 (scanner quality), #445 (benchmark), #1523, #911. Read this before changing the
Tree-sitter scanner, and add new results here. This note authorizes no implementation.

The figures describe the scanner before imports were followed, except in
[After following imports](#after-following-imports), [After fuller call rules](#after-fuller-call-rules) and
[C: Linux and Redis](#c-linux-and-redis).

## The short version

- Menhir found 37% to 54% of the real call links in three TypeScript projects and 49% in a Go one. The
  Python scanner found 64.5% before its new rules.
- What it reports is nearly always right: 34 of 9,102 links were wrong.
- In a project that imports through a path alias such as `@/`, every alias import was missed. In one, that
  hid all dependents of 76 of 262 imported files. `blast_radius` then said "Affected tests: none found
  (project fully indexed)".
- That is fixed. Every source file in the three TypeScript projects now gets its complete test list, where
  63 of 580 did in the largest.
- After three rounds of rules Menhir finds 76% to 93% of the TypeScript call links and 78% of the Go ones, with
  no wrong link known in the four projects. Between 12% and 22% of called functions still show no caller.
- What is left is mostly calls to nested functions, Go types that need one more step to read, and types that
  only a compiler can infer. The last kind is 0.3% of the links in one project, 3% in another and 15% in
  Hono, so a compiler index (SCIP) helps some projects a lot and others hardly at all.
- In C it finds 88% of the calls written in Linux code, up from 49%, and 93% in Redis, up from 47%. SCIP is
  not worth adding for C: at most the last 12% in Linux, for one set of build options at a time.

## Setup

- Menhir at `3632abc7`, scanned with `ProjectScanner`, tree-sitter 0.27.0 and tree-sitter-language-pack
  0.13.0. #1703 changed no link in these four repositories. No graph database was used, except for the
  memory figures.
- TypeScript reference: the TypeScript 6.0.3 compiler, asked for the declaration behind every call,
  `new`, `super()` and JSX component. Go reference: `go/types` from Go 1.27.5.
- None of the projects' packages were installed. Path aliases and workspace package names were given to
  the compiler by hand. A folder that asks for a published version of a repository package does not get
  the repository's copy.
- A call link is a (caller, called function) pair, both in the repository. The caller is the outermost
  named function, or the method of a class. Same-named functions in one place count as one, because the
  graph keys them that way.
- Calls outside any named function have no caller and are not counted. In TypeScript that covers most
  test bodies, which are unnamed functions passed to `it()`.
- Control: shuffling the called functions dropped agreement to between 1.0% and 2.8%.
- Every link that the reference did not confirm was read by hand.

| Repository | What it is | Code files | Scan time |
|---|---|---|---|
| Private front end | React and Astro app, TypeScript | 371 | 2.2 s |
| Hono `4e045df8` | Web framework, TypeScript | 429 (418 indexed) | 4 s |
| Excalidraw `c2afe49b` | React drawing app, a workspace of packages | 858 | 9.5 s |
| Caddy `5d7ae8ca` | Web server, Go | 437 | 4.5 s |

Hono's other 11 files sit under a root `build/` folder, which the scanner always skips. The Go reference
saw 413 of Caddy's files; the other 24 are for other systems or build tags.

## Call links

| | Private front end | Hono | Excalidraw | Caddy |
|---|---|---|---|---|
| Real links | 1,506 | 1,905 | 11,257 | 7,009 |
| Found | 616 (40.9%) | 1,031 (54.1%) | 4,128 (36.7%) | 3,422 (48.8%) |
| Missed | 890 | 874 | 7,129 | 3,587 |
| Found, callers outside tests | 39.5% | 68.2% | 37.9% | 51.2% |
| Wrong, of the links Menhir reports | 0 of 616 | 12 of 865 | 8 of 4,184 | 14 of 3,437 |
| Called functions that show no caller | 481 of 922 | 354 of 790 | 1,843 of 3,693 | 546 of 1,688 |

Hono has more links found than reported because one stored link can cover several same-named functions.

### TypeScript by kind of call

Found of real:

| Kind of call | Private front end | Hono | Excalidraw |
|---|---|---|---|
| Plain name | 616 of 966 | 927 of 1,107 | 3,437 of 7,099 |
| Method on another object | 0 of 1 | 80 of 375 | 397 of 2,168 |
| `this` or `super` method | none | 24 of 46 | 290 of 775 |
| JSX component | 0 of 274 | 0 of 155 | 0 of 540 |
| To a nested function | 0 of 107 | 0 of 75 | 0 of 361 |
| Function held in an object | 0 of 140 | none | 0 of 97 |
| Constructor | 0 of 5 | 0 of 101 | 0 of 147 |
| Method declared on an interface | 0 of 13 | 0 of 39 | 0 of 43 |
| `module.function()` and other | none | 0 of 7 | 4 of 27 |

### Go by kind of call

| Kind of call | Real | Found |
|---|---|---|
| Method on another object | 3,224 | 1,092 |
| Plain function, same file | 1,231 | 1,212 |
| `package.Function()` | 977 | 242 |
| Plain function, same package, another file | 805 | 408 |
| Own method, same file | 479 | 468 |
| Method declared on an interface | 216 | 0 |
| Own method, another file or an embedded type | 77 | 0 |

## Import links

| | Private front end | Hono | Excalidraw |
|---|---|---|---|
| Real links | 1,062 | 1,096 | 4,729 |
| Found | 349 (33%) | 976 (89%) | 3,459 (73%) |
| Missed: path alias or workspace package name | 704 | 104 | 1,254 |
| Missed: everything else | 9 | 16 | 16 |

- Relative imports work: 4,374 of 4,393 between code files were found.
- 129 of the 704 are imports made by `.astro` pages. The scanner stores those pages but does not read them.
- Dynamic `import()` is mostly missed: 5 of 33.

What that does to the answers, with the traversal rules of `query_blast_radius`:

| Source files | Private front end | Hono | Excalidraw |
|---|---|---|---|
| Have a dependent | 262 | 226 | 601 |
| ... all shown | 114 | 201 | 526 |
| ... some missing | 72 | 24 | 60 |
| ... none shown | 76 | 1 | 15 |
| Have a test that reaches them | 158 | 185 | 580 |
| ... all listed | 54 | 123 | 63 |
| ... some missing | 32 | 61 | 440 |
| ... none listed | 72 | 1 | 77 |

`affected_tests` tells the reader to run the full suite when it finds none. `blast_radius` said "project
fully indexed", because coverage counts files and not imports (#911).

Go is different, because a file imports a whole package:

- All 653 package imports were resolved. Menhir links the importer to every file of the package, and a test
  to every file beside it. Of the 10,203 links whose target the reference saw, 1,510 reach a file whose
  code the importer uses.
- Files of one package use each other without an import. Of 364 such links between files that are not
  tests, Menhir has none.
- Lists are therefore too long and also incomplete: the median file shows 8 tests where 1 uses it, and 25
  of 197 files with tests miss at least one.

## Why links are missed

One link can need several fixes. The first number counts the links that need each fix. The percentage is
the share found after that fix and the ones above it, if each worked perfectly. These are ceilings worked
out from the reference, not a prototype.

| Fix | Private front end | Hono | Excalidraw |
|---|---|---|---|
| Follow names through imports: aliases, package names, re-exports, renames | 420, 59.6% | 100, 56.9% | 3,128, 55.4% |
| Count JSX and constructors as calls | 279, 77.9% | 270, 64.3% | 687, 59.2% |
| Store more functions: object members, arrow properties, wrapped components | 221, 92.0% | 228, 70.8% | 2,662, 73.3% |
| Lift the limit of 60 functions per file | 0, 92.0% | 220, 75.1% | 1,066, 80.5% |
| Read receiver types that are written down | 9, 92.6% | 98, 80.1% | 1,419, 93.1% |
| Give nested functions a node, or roll them up | 111, 99.7% | 132, 86.9% | 337, 96.1% |
| Left: types a compiler must infer | 5 | 248 | 429 |

| Fix | Caddy |
|---|---|
| Look functions up across the whole package | 1,206, 65.7% |
| Store interface methods | 216, 65.7% |
| Lift the limit of 60 functions per file | 159, 66.4% |
| Read receiver types, written or from a declared return type | 2,346, 99.8% |

### Bugs found on the way

All are fixed now.

- **Go `package.Function()` works for one file per package.** The import map keeps one file for each
  package name, the last one listed. 243 of 244 links into that file are found and 0 of 733 into the
  others. The order comes from `os.walk`, so it can differ between machines. This is #1523, which expects
  wrong links; here the effect is missed ones. Dropping ambiguous names, as it suggests, would lose the 243.
- **`await load<T>()` is missed.** Tree-sitter reads `await load` as the function. `await load()` is fine.
- **Abstract classes are not stored**, and their methods lose the class name, so `this.method()` fails.
- **A bare name falls back to any imported file that defines it.** The name was never imported, so this
  is a guess. It gave 6 of Hono's 12 wrong links and 3 of Caddy's 14.
- **A local variable is taken for a function of the same name in the file.** That gave Hono's other 6,
  such as `setCount` from `useState`.
- **Variable types are kept per file, not per function.** In Caddy, `RegisterOnShutdown` on a local
  `http.Server` named `server` is linked to Caddy's own `Server.RegisterOnShutdown`.
- **An object's method inside a class body is stored as the class's own.** `get` of a `Proxy` handler
  became Excalidraw's `App.get`, and four `Map.get` calls were then linked to it.

## Ranked fixes

| # | Fix | Size | Why here |
|---|---|---|---|
| 1 | Done: resolve `tsconfig` path aliases and workspace package names, then follow re-exports and renames | Medium | It repairs imports, so dependents and tests too, not only calls |
| 2 | Done for calls: look Go functions up across the package. Open: link files of one package | Small | 49% to 66% by itself. Settles #1523 |
| 3 | Done: count JSX and `new` as calls, and store abstract classes | Small | Three TypeScript projects gain, and a component used in JSX shows no caller today |
| 4 | Done: store object members, arrow properties, wrapped components and interface methods | Medium | Data layers written as objects are invisible today. Adds 10% to 30% more functions, which count toward the 20,000 cap |
| 5 | Done: raise the limit of 60 per file to 200, as in Python | Small | 11 files hit it in Hono and Excalidraw, and those are large files. Two of Hono's test files still do |
| 6 | Done: read written receiver types, per function instead of per file. Open in Go: chains such as `a.b.Run()`, embedded structs and declared return types | Large | The largest gain for Go. Also removes most of Caddy's wrong links |
| 7 | Read imports in `.astro` pages | Small | 129 links, one project |
| 8 | Give nested functions a node, or roll them up, as Python does | Medium | The largest group still missed in TypeScript: 609 of 1,355 links |
| 9 | Accept a SCIP index | Large | Only for inferred types: 619 of the 1,355 links still missed, 280 of them in Hono |

SCIP would find nearly everything at once, but each project must then be installed and built to make the
index. The other items need only the source.

## After following imports

TypeScript and JavaScript imports now follow `paths` and `baseUrl` in `tsconfig.json` or `jsconfig.json`,
`extends` and references included, and the names of packages in the same workspace through their `exports`.
Names are followed through re-exports and renames to the function they stand for. `import()` and
`require` count as imports, also inside a function. A bare name that was not imported no longer takes the
function of an imported file.

| Before, after | Private front end | Hono | Excalidraw |
|---|---|---|---|
| Import links found | 33%, 87% | 89%, 97% | 73%, 100% |
| Files with a dependent: all shown | 114, 214 of 262 | 201, 213 of 226 | 526, 601 of 601 |
| ... none shown | 76, 22 | 1, 0 | 15, 0 |
| Files with a test: all listed | 54, 158 of 158 | 123, 183 of 183 | 63, 580 of 580 |
| Call links found | 40.9%, 59.4% | 54.1%, 57.1% | 36.7%, 56.8% |
| Wrong call links | 0, 0 of 894 | 12, 7 of 901 | 8, 5 of 6,425 |
| Called functions that show no caller | 481, 402 of 922 | 354, 344 of 790 | 1,843, 1,604 of 3,693 |

- Caddy's links are unchanged.
- The call links are at the ceiling worked out for this fix. The rest needs the other rows.
- What the front end still misses are its 129 imports from `.astro` pages. Hono's 32 come from files under
  the skipped `build/` folder.
- 36 links that Excalidraw had are gone, and none of them was confirmed by the compiler. 33 came from a guess
  that was right by luck, such as `t` from `useI18n()`, and three were wrong.
- When an import surely names project code but no configuration says which file, or a page such as `.astro`
  imports code that Menhir does not read, the answers say how many files that applies to and no longer say
  "fully indexed". That is 26 files in the front end, all pages, none in Hono and 2 in Excalidraw. An
  alias that only a bundler knows still goes unnoticed unless it starts with `@/`, `~/`, `#` or `$lib/`.
- npm and Yarn link a workspace package only when its version fits the range that is asked for, and pnpm
  only for `workspace:` or when `pnpm-workspace.yaml` says so. Otherwise there is no link.
- Scan time did not change measurably: 9.2 to 9.3 s before and after on Excalidraw, run in turn.
- Neo4j memory, with a made-up project of Excalidraw's size (1,410 files, 4,732 symbols) and the 512 MB heap of
  `deploy/docker-compose.full.yml`: a first publication went from 126 to 133 MB, and replacing every row, as
  the scan after this update does once, from 181 to 192 MB. With 10,000 call links it took 207 MB and passed.
- With the 384 MB heap of the CI database that replacement passed with the old links and failed with the new
  ones, twice, while committing. Neo4j then had to be restarted, so a server that small is not safe for a
  project of this size.

## After the scoping rules

#1523 and #1524 replaced guessing by name with scoping rules for the Tree-sitter languages, on top of the
import changes above. Scanner output on 17 repositories (TypeScript, JavaScript, Java, Kotlin, Go, Rust,
C++), calls into Python files left out, compared with `main` at `4851b9084`:

| Call links | Before | After | Gone | New |
|---|---|---|---|---|
| All 17 repositories | 46,250 | 52,221 | 138 | 6,109 |

- The new links are nearly all outside TypeScript and JavaScript. They were not checked one by one.
- 48 of the 138 are TypeScript or JavaScript, and all were read. Most were right: calls on a local
  `const x = new C()`, which gets no type because inferring it kept producing wrong links in constructed
  cases, and calls to a function declared inside another. About ten in Reasonix follow a field of an
  intersection type or of `this.options`, or a local narrowed from a union. At least six were wrong.
- 43 are in Cataclysm-DDA. Their names were read, not the source: some were right, such as calls through
  a chain of fields.
- These are counts, not recall or precision, because no compiler was used as the reference.
- Known wrong links that `main` does not draw, from constructed cases: a nested Java type whose outer class
  differs, a field of a C++ class when two namespaces hold a class of that name, and a TypeScript class whose
  static method has the name of a method it inherits or of an instance method the call meant. Searching only
  the declaring file fixed the C++ case but removed 232 links in Cataclysm-DDA. An override made by
  assignment (`this.run = make()`, `A.prototype.run = ..`) is not seen, so the parent's method is linked. So
  is a `module.exports` method replaced in a rare form: destructuring, `delete`, a second key of the same
  name, a comment inside the assignment, or another file. An arrow-function field of an abstract class can
  link to a method of the same name on an object in that file.
- Known wrong links that `main` draws too: a method called on an imported value that is neither a class nor
  made by `new` goes to the only function of that name in its file, so `list.map()` on an exported array can
  reach an unrelated `map` there. The same holds for a class whose parent is an expression, a value or in a
  namespace of the file.
- Known right links that `main` draws and this does not: a static call on a class inside a namespace of the
  same file, a function of a namespace merged with a class, a file that imports its own object through
  another module, methods given to a constructor or added to a class (`new Vue({ methods })`,
  `Object.assign(Api.prototype, ..)`), a class whose name a class inside a function also has when that one
  has a field of the method's name, `self` set as `this as A`, `this!`, `(this)` or after its declaration, a
  class reached through a local object or a static member (`new lib.X()`, `extends lib.Base`), and a method
  attached to a function that shares its name with an `export declare namespace`.

## After fuller call rules

TypeScript and JavaScript now have a call resolver of their own, and the other languages keep the scoping rules
above with a few additions. The four projects are measured as before. "Before" is `main` at `3f96915d`, with the
scoping rules.

| Before, after | Private front end | Hono | Excalidraw | Caddy |
|---|---|---|---|---|
| Call links found | 59.4%, 92.1% | 55.2%, 75.7% | 56.6%, 93.2% | 72.6%, 77.6% |
| Found, of real | 894, 1,387 of 1,506 | 1,051, 1,443 of 1,905 | 6,370, 10,488 of 11,257 | 5,089, 5,440 of 7,009 |
| Wrong | 0, 0 of 1,388 | 2, 0 of 1,158 | 5, 0 of 10,792 | 0, 0 of 5,440 |
| Called functions that show no caller | 402, 118 of 922 | 351, 173 of 790 | 1,600, 455 of 3,693 | 343, 240 of 1,688 |
| Functions and classes stored | 1,280, 1,414 | 2,340, 3,006 | 4,731, 5,987 | 4,554, 4,748 |

The compiler does not confirm 1, 4 and 339 of the TypeScript links. Checked against the code, they are right: it points to the
property or the alias, and Menhir to the function behind it. 216 of them start in a function that a class field
hands to a wrapper, as in `onKeyDown = withBatchedUpdates(...)`, which the reference does not count as a caller. Nine lead from `memo(Card)` to `Card`. Import links did not change.

| Rule | Languages |
|---|---|
| Making an object with `new` is a call of its class, as Kotlin's `Foo()` is | TypeScript, JavaScript, Java, Kotlin, C++ |
| A component in JSX, and `super()`, are calls | TypeScript, JavaScript |
| Functions held in objects, class fields, `memo` and the like, namespaces, default and CommonJS exports are stored | TypeScript, JavaScript |
| Abstract classes, constructors and interface or trait methods are stored | TypeScript, Java, Go and Rust, where the language has them |
| A value has the type that is written, that `new` or a declared return type gives, or of the object it was taken from | TypeScript, JavaScript |
| A call follows inheritance, getters and object members, over any number of steps | TypeScript, JavaScript |
| The methods of a type are found in every file of its package | Go |
| 200 functions per file | All |

No link is made because two names match. A local name hides an imported one, a `let` that is set again has no type,
and a receiver without a known type gets no link. The scoping rules left `const x = new C()` without a type,
because inferring it gave wrong links in constructed cases. Those cases are tests, and pass with the type.

What is still missed, counted by what each link needs. One link can need several:

| Needs | Private front end | Hono | Excalidraw |
|---|---|---|---|
| Nested functions | 112 | 133 | 364 |
| A type that only a compiler infers | 5 | 280 | 333 |
| A function that is not stored | 8 | 75 | 178 |
| More than 200 functions in one file | 0 | 131 | 0 |
| All missed links | 119 | 462 | 769 |

With nested functions done as well, a perfect scanner would reach 99.7%, 85.3% and 97.0%. The rest is what SCIP
could add: 0.3%, 14.7% and 3.0%. In Hono, 252 of its 280 links are methods of `c`, the request context that every
handler gets as an untyped parameter. A web app written with such a framework would have the same gap.

In Caddy, 1,569 links are missed. 863 need the declared return type of a function, about 620 a written type that is
reached through a field, an embedded struct or an interface, and only 5 need more than what the source says. Go
does not need SCIP.

- Known limits: a union of two classes gives no link, a type that is declared again inside a function or namespace is
  not followed anywhere in that file, and what a call to an unknown function returns has no type.
- Kotlin, Java, Rust and C++ projects were not measured. For them only unit tests show that the additions work.
- Neo4j memory, for a made-up project of Excalidraw's new size (5,928 symbols, 10,563 call links) and the 512 MB
  heap: a first publication takes 170 MB and replacing every row 260 MB, up from 133 and 192 MB with the old
  counts. With 15,000 call links it is 278 MB. The 384 MB heap of the CI database was already too small for a
  project of this size and was not tried again.
- Excalidraw scans in 11.0 to 13.6 s, against 11.4 to 12.8 s before, run in turn.
- The most functions stored in one project is 5,987, against the project cap of 20,000.

## C: Linux and Redis

"Before" is `main` at `fddec53b`, "after" adds the linkage rule below. The reference is Clang 18, asked for the
function behind every call.

- **Linux:** Ubuntu's `linux-source-6.8.0` (6.8.0-163.163). Measured are the 2,821 `.c` files that the standard x86 build
  compiles, with every header in `include/` and `arch/x86/include/` and the others those files use: 10,287 files. The file and symbol limits
  were lifted for this. All 2,844 compiled files, 23 of them generated, were read without errors.
- **Redis:** 7.0.15 with the limits in place, 140 `.c` files including its bundled Lua and hiredis. It was not built, and five
  files had an error, such as a missing generated header. The rule was written on Linux, and one parsing case was added
  after reading Redis's misses.
- A call is "written" when the called name stands in the caller's own text. Links whose caller is made by a macro or by the
  build are left out: 59,852 in Linux, 16 in Redis.

| Before, after | Linux | Redis |
|---|---|---|
| Written calls found | 49.3%, 87.7% | 47.2%, 93.0% |
| Found, of real | 127,698, 227,235 of 259,098 | 6,923, 13,654 of 14,679 |
| ... in the same file | 75,696, 75,699 of 75,885 | 5,097, 5,097 of 5,100 |
| ... in a header | 46,608, 86,845 of 97,359 | 125, 537 of 576 |
| ... in another `.c` file | 5,390, 64,665 of 72,678 | 1,701, 8,020 of 8,035 |
| ... function not stored | 0, 0 of 8,977 | 0, 0 of 967 |
| Not in this build, of the links drawn | 6.0%, 4.8% | 5.0%, 3.2% |
| Called functions that show no caller | 17,247, 4,705 of 69,473 | 732, 225 of 3,484 |

The real total of Linux also counts 4,199 written calls to functions that a macro makes, of which 4 and 26 are found; Redis has one.

**The rule.** C has one definition of a function that is not `static` in a program. A call reaches it when the calling file, or a
header it reaches over any number of includes, declares the function. Without a declaration, a single definition in such a header counts. Two candidates
give no link, except that a test's replacement serves only tests, and that a `.c` file beside the declaring header wins.

- Links not in this build come from code or versions of a function that another build option uses. 28 of Linux's 8,107 from before the rule
  were read, and all 28 were of this kind; the new ones were sorted by script. `memset` and `memcpy` are 3,461 of the 8,482 new ones: x86 has its own in assembly, and
  the link goes to the C version in `lib/string.c`.
- 1,530 right links in Linux are gone, nearly all calls of `spin_lock` and its kin. Two headers define those, one for
  real-time builds, and the old scanner saw only one of them.
- Left in Linux: about 14,000 calls where a build option picks between versions of a function, 8,977 where the parser
  trips over a macro and stores no function, and 4,173 to functions that a macro makes. 51,853 more calls are hidden inside macros.
- Calls through function pointers have no target for the compiler either.
- `scip-clang` was not run. It uses the same compiler, so Clang's answers are the most it could give. An index needs the kernel built,
  10 minutes on 4 cores, and covers 2,821 of its 33,598 `.c` files.

**Size.** `lib/test_bpf.c` nests 2,099 levels deep and ended every scan of the kernel with a `RecursionError`. The walkers of whole files now
keep their own stack, and output for Go, Java, C++ and Rust standard library sources is identical. The whole kernel now scans in 125 s, but the limits keep 5,000 of
78,040 files and 19,961 symbols. Almost no header is among them, so only 5.5% of the written calls are found. Large C projects need the limits
raised, or a choice of folders.

Scan time for the measured part of Linux did not change measurably: 198.2 s before, 197.8 s after, each beside other work.

## Limits

- Three TypeScript projects, one Go project and two C projects. Kotlin, Java, Rust, C++ and plain JavaScript
  projects were not measured, so for them only unit tests show that the new rules work.
- The ceilings assume perfect rules. The Python rules came close to theirs, but nothing here proves that
  for TypeScript.
- Without the packages, the compiler could not type some receivers: 455 calls outside tests in the front end,
  109 in Hono and 1,977 in Excalidraw. Most names belong to libraries. Those that match a function in
  the repository number 41, 23 and 839. In Caddy, 1,921 calls had no target.
- Calls through a variable, a prop or a value returned by a hook are not counted as links: 893, 330 and
  1,970 outside tests. The compiler points to the variable, not to a function.
- Calls made in `.astro` pages were not scored, only their imports.
- The private project is described by totals only, so nobody else can repeat that column.
- Nothing here shows that better links help an agent finish a task (#445).
