## 2026-12-26 - An erase no longer leaves a second processed copy when two copies compete

- When a memory was erased while it was being processed, two processed copies of its text could
  exist and the erase removed only the one linked to the memory. The copy that loses that link is
  now erased too, and an erase of it that is interrupted is finished by the hourly cleanup (#883).
  Workers that use the current write check cannot create the second copy; it comes from a worker
  that runs without that check, such as one from an older version.
