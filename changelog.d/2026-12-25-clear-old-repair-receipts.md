## 2026-12-25 - old View repair receipts no longer keep an erased subject's name (#895)

- Before 0.4, an erase left a repair receipt that could hold the subject's name. Menhir now clears those names, and old error text, at every normal start (not in candidate-readonly mode); `menhir erasure-blank-views --apply` still does it by hand. If the clearing fails, Menhir logs a warning, starts anyway and tries again at the next start.
- The last error of a repair that will be retried is cleared too, so it shows again only after the next attempt.
- Claiming a repair no longer copies a name from the View back onto its receipt.
