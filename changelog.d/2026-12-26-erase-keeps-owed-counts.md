## 2026-12-26 - An erase no longer forgets counts that still have to be rebuilt

- Erasing a memory or a namespace made Menhir read the affected namespaces again, but also threw away
  their list of counts still waiting to be rebuilt, so those counts could stay wrong. The list is now
  kept, without the erased memories. Erasing a whole namespace still deletes that namespace's own
  list. (#1656)
- A counting pass that is running while an erase happens is still stopped and starts again.
