## 2026-12-22 - `ingest-apply --stage projections` waits out a namespace erase

- If a namespace in the run is being erased, `menhir ingest-apply --stage projections --apply` now stops before creating the rebuild work for that batch and prints `Refused: an erase is in progress ...`. Run the same command again once the erase has finished: it continues without duplicating work, or, if the erase removed anything the run covers, asks for a new dry run.
