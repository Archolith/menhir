## 2026-12-23 - `menhir setup --check` works for an installed package (#1584)

- `src/menhir/cli/cli_setup_apply.py`: Outside a source checkout the command stopped with a Git error instead of printing the status. Git hooks are now reported as skipped there, as `menhir setup` already does (`S6.3.2 F08`).
