## 2026-12-25 - saved lab runs are deleted once at upgrade (#895)

- Older versions saved Recall Lab and Extraction Lab runs, which can quote a memory that was erased later. The first start of this version deletes them all, so the lab history in the Explorer becomes empty. The labs already stopped saving new runs. If the deletion fails, Menhir logs a warning, starts anyway and tries again at the next start.
