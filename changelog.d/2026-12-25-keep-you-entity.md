## 2026-12-25 - Keep the "you" entity when a memory is erased (#883)

- Erasing a memory no longer deletes the anchored "you" entity of its namespace: its text is
  scrubbed and it is rebuilt from the remaining sources, which can leave it with an empty summary.
  The separate inferred "you" entity can still be deleted, and erasing a whole namespace deletes
  both. Deleting the "you" entity by its own id still works.
- After an erase finishes, also one retried after a restart, history recorded afterwards for the
  "you" entity is saved. Before, it was silently dropped forever.
- A background pass at startup repairs databases already affected, except ids whose erase epoch is
  unknown, which stay blocked.
- On FalkorDB, a memory erase no longer lists an entity as deletable when a fact from another
  memory still supports it.
