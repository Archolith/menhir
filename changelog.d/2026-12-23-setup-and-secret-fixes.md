## 2026-12-23 - Setup checks write nothing, and blank or malformed values are handled safely (#1577, #1659, #1579, #1558, #1456, #1457)

- `src/menhir/config/settings_helpers.py`, `src/menhir/config/settings_model_env.py` (#1577): an empty environment variable now counts as unset. `X=` therefore no longer turns off a feature that is on by default; use `false`. The OAuth scope lists, allowed algorithms and trusted proxy peers are the exception, where empty still means none, and a blank auto merge/delete mode is still rejected.
- `src/menhir/config/settings_helpers.py` (#1659): an address that cannot be parsed is now shown as `[unparseable-uri]` instead of being passed through with its credentials.
- `src/menhir/env_file.py` (#1579): an `ENV_FILE` that does not point to a file now logs one warning. It was skipped silently.
- `src/menhir/cli/up.py`, `src/menhir/cli/cli_setup_apply.py`, `src/menhir/cli/cli_setup_discovery.py` (#1558): `menhir up --check`, and `menhir` with no arguments, no longer write `.env`, create the state directory, or create or re-save an embedded Falkor store. They print the `.env` changes they would make.
- `src/menhir/services/secret_scan.py`, `src/menhir/infrastructure/secret_scan_queries.py` (#1456): `menhir secrets scan` now reads a node's `kind`.
- `src/menhir/services/secret_scan.py` (#1457): `menhir secrets scan` now reads a node's `type`, and no longer prints a `type` that holds a credential.
