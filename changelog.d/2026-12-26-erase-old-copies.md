## 2026-12-26 - The erase cleanup finds older copies of an erased memory

- A memory that was processed more than once can have several processed copies, and only one is
  linked to it. The regular cleanup skipped the others when there were several, when one was
  already linked, or when a copy came from an earlier attempt, so they kept the erased text. It now
  erases them too, also when the memory itself is already gone (#883).
- A copy is erased only if its name ends with the erased memory's ID, both are in the same
  namespace, no memory links it, and no live memory has the same name. This can take a little over
  an hour after the erase.
- A copy whose erase keeps failing no longer holds back the cleanup of other copies.
- Not found: copies whose name was changed, copies of captured messages, copies left by a namespace
  erase, and copies of memories erased by a release that kept no erase record.
