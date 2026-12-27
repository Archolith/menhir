## 2026-12-27 - The watchdog keeps trying when Menhir fails to start

- `menhir serve-watch` now retries when the server fails to start, for example because the database is down. It used to report that another server owned the port and stop for good. When the server fails during startup, `menhir serve` now exits with code 1 instead of 3, the code for a port that is already taken.
