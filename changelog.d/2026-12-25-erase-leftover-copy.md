## 2026-12-25 - erasing by the id of a missing episode removes the copy it left behind (#895)

- Releases before 0.3.0 erased only one of a memory's two stored copies. Erasing again with the id of the missing Graphiti episode now finds the surviving queue copy, and erases it with its captured turns and their projections.
- A caller limited to one namespace reaches only copies in that namespace. Without a namespace, copies found in more than one namespace are left alone.
- If the queue copy was the one erased, the surviving episode has no link back to it, so only erasing the namespace, or erasing by the episode's own id, removes it.
