## 2027-01-01 - reads hide text while an erase is running (#1924, #1966, #1981, #1991, #1993, #1994, #1998, #2005)

- While an erase is running, its text no longer shows in todos, reminders, artifacts, artifact questions, the review inbox, memories linked to code, or Views and counters. Lists leave the item out; a lookup by id says the text is withheld.
- Recall checks again, just before it answers, that nothing it already read, including source memories, is being erased or was erased in the meantime.
- Conflict scans and reviews, consolidation, compression, embedding repair and the `retire` judge no longer send text that is being erased to the model or the embedder. `scan_for_conflicts` now also returns `skipped`, the number of memories it could not check because they are being erased or because their search failed; before, a failed search counted as a clean scan.
- Approving a candidate that is being erased is refused with `erase_in_progress` or `erased`.
