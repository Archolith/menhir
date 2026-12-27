## 2026-12-27 - The watchdog keeps trying when Menhir fails to start

- `menhir serve-watch` now retries when the server fails to start, for example because the database is down. It used to report that another server owned the port and stop for good. In this case `menhir serve` and `menhir up` now exit with code 1 instead of 3; 3 still means the port is taken.
