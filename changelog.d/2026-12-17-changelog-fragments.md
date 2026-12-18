## 2026-12-17 - Changelog fragments replace top-of-file edits

- Each change now adds its own `changelog.d/YYYY-MM-DD-<slug>.md` (or `.agent/changelog.d/` for agent docs) instead of editing the top of `CHANGELOG.md`, so queued PRs no longer conflict.
- `python scripts/changelog_fold.py` validates the fragments and folds them verbatim, newest first, into the changelog; `--check` validates only.
- `scripts/release.py` refuses to tag while `changelog.d/` still holds unfolded fragments.
