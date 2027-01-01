## 2027-01-01 - reads hide text while an erase is running (#1924, #1966, #1981, #1993, #1994, #1998, #2005)

- While an erase is running, its text no longer shows in todos, reminders, artifacts, artifact questions, the review inbox or Views. Lists leave the item out; a lookup by id says the text is withheld.
- Recall checks again, just before it answers, that nothing it already read is being erased or was erased in the meantime.
- Conflict scans and consolidation no longer send text that is being erased to the model or the embedder.
- Approving a candidate that is being erased is refused with `erase_in_progress` or `erased`.
