## 2026-12-27 - Restart Menhir on Linux without waiting for the port

- Starting Menhir soon after it stopped no longer fails with "already in use; another server owns it" when nothing is running. `menhir serve-watch` also no longer gives up for this reason after the server crashes.
