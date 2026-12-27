## 2026-12-26 - `MENHIR_STRUCTURE_MAX_FILES` lowers the file cap of a structure scan

- A structure scan keeps at most 100,000 files (#1487). `MENHIR_STRUCTURE_MAX_FILES` lowers that
  for every scan the server runs, for a machine that cannot hold a large index or a test that needs
  the cap to bind. It cannot raise the cap. Unset or empty keeps 100,000. A value that is not a
  whole number above 0 keeps it too, with a warning in the log.
- The scan-cap step of the `stdio-e2e` isolation lane wrote one file more than the cap, so once the
  cap rose to 100,000 its scan outlasted the call and the nightly run failed. That lane now runs its
  backend with a cap of 200.
- Setting, changing or clearing `MENHIR_STRUCTURE_MAX_FILES` re-scans a project that did not change
  on disk, so its index takes the new cap.
