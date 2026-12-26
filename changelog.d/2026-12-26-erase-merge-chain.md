## 2026-12-26 - Erasing a memory follows its text through a chain of merges (#902)

- Conflict resolution can merge memory A into B, and later B into C. If B or C was rewritten in between, C no longer showed which part came from A, so erasing A left it there.
- Each merge now records which memories' text came along. Erasing A also cuts B's part out of C, and C keeps its own text when a clean copy of it is left. B is not deleted: it goes back to its own text.
- This applies to merges from now on. Still missed: older chains, and text carried by a duplicate merge and then rewritten. See `docs/your-data.md`.
