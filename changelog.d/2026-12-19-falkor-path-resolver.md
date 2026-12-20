## 2026-12-19 - Share the default FalkorDBLite path (#1203)

- FalkorDBLite setup and runtime now share state directory precedence and dotenv expansion. If the default depends on a relative directory, set `MENHIR_FALKOR_PATH` to the absolute path of the existing database. No files are moved.
- Hooks expand `~` in `ENV_FILE`, reject relative overrides and can load an installed configuration from the state directory without reading an unrelated project's dotenv file.
- Falkor setup rejects blank shell overrides for the backend and database path. To persist a shell-only database path, pass it explicitly with `--falkor-path`.
