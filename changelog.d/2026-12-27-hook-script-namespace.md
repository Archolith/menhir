## 2026-12-27 - Capture scripts use the same namespace as add_memory (#1784, #1194)

- The Claude Code, Codex and OpenCode capture scripts no longer store messages in a namespace named after the project folder. Without `MENHIR_TURN_NAMESPACE` they use the server's default, where `add_memory` writes, so a message and the memory saved from it are linked. Messages captured earlier stay in the folder-named namespace. To keep using that namespace, set `MENHIR_TURN_NAMESPACE` to the folder name.
- The capture and memory-admission scripts send `MENHIR_CLIENT_NAME` when it is set, so a server's `MENHIR_CLIENT_NAMESPACES` pin applies to them.
- The memory-admission script writes a line to its failure log when Menhir does not link the memory to the message.
