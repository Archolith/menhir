## 2026-12-28 - A merge undo waits while an erase is in progress

- Undoing a merge no longer moves claims back while an erase in that namespace is in progress or a
  failed one still holds it. The undo is refused with nothing changed, and the repair pass completes it once the
  erase has finished. This applies to scoped and unscoped undos.
- The undo now also removes the rebind record of a claim that has since been erased.
