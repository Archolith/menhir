## 2026-12-27 - Safer setup updates to dotenv files (#1204)

- Multiline quoted values are updated in place instead of being split or duplicated.
- Values containing literal `${...}` interpolation are rejected before the file is written.
- Earlier duplicate entries referenced by an intervening `${KEY}` interpolation are preserved.
- Bare keys are distinguished from explicit empty values, so `KEY=` is written for an empty value.
- All updates are validated and planned before anything is written to disk.
