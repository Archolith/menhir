## 2026-12-27 - Capture scripts use the same namespace as add_memory (#1784, #1194)

- The Claude Code, Codex and OpenCode capture scripts no longer store messages in a namespace named after the project folder. Without `MENHIR_TURN_NAMESPACE` they use the server's default, where `add_memory` writes unless it is given a namespace, so a message and the memory saved from it are linked. Messages from all your projects now go to that one namespace.
- Messages captured earlier stay in the folder-named namespace. If your recall hook uses `--workspace <folder>`, or your agent saves memories to a named namespace, set `MENHIR_TURN_NAMESPACE` to that name for the project; otherwise new messages do not show up there.
- The capture and memory-admission scripts send `MENHIR_CLIENT_NAME` when it is set, so a server's `MENHIR_CLIENT_NAMESPACES` pin applies to them.
- The memory-admission script writes a line to its failure log when Menhir does not link the memory to the message.
