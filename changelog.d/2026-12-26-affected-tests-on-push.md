## 2026-12-26 - pull request pushes run only the affected tests

- A push to a pull request now runs only the tests the change can affect, on Ubuntu with Python 3.12. The merge queue still runs the whole suite, Windows and Python 3.13 included, before the change reaches `main`.
- `python scripts/select_tests.py --base origin/main` prints the pick. It follows imports from each test file to the changed files, and tests that read the repository itself always run. When it cannot tell what a change affects, everything runs as before.
- The run's summary names every test file it left out.
- The release script and the PyPI publish workflow no longer accept a pull request run as proof that a commit is green, because it can be partial.
