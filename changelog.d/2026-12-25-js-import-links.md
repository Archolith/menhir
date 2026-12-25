## 2026-12-25 - TypeScript and JavaScript imports are followed through aliases, packages and re-exports (#1487, #911)

- The code graph follows `paths` and `baseUrl` from `tsconfig.json` or `jsconfig.json`, packages of the same workspace, `package.json` `imports`, and `import()`. In a front end that imports through `@/`, 87% of the import links are now found, up from 33%; in Excalidraw all but one, up from 73%.
- `blast_radius` and `affected_tests` list what those imports reach. In three TypeScript projects every file now gets all the tests that reach it.
- An imported name leads to the function it stands for, also when an `index.ts` re-exports or renames it. Between 57% and 59% of the real call links are found in those projects, up from 37% to 54%.
- A TypeScript or JavaScript call to a name the file never imported no longer links to an imported file that happens to define one.
- When some files import project code in a way Menhir cannot follow, `blast_radius` and `affected_tests` say how many, and an empty answer no longer says "project fully indexed". Imports inside `.astro`, `.svelte` and `.vue` files are not read, so such a file counts when it uses project code. The note is left out for files that no script can import, such as Python ones.
- The scanner version is now 19, so each local project is rescanned once by the watcher or its next ingest. Remote clients must update: a server refuses a scan sent by an older scanner.
