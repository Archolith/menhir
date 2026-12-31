# Contributing to Menhir

Menhir has one maintainer. Issues and pull requests are welcome; expect replies within about
a week. For a security issue, do not open an issue: follow [SECURITY.md](SECURITY.md).

## Before you start

- **Bugs:** open an issue with the bug template. Include the Menhir version
  (`pip show archolith-menhir`), the OS and Python version, and the smallest steps that
  reproduce it.
- **Changes larger than a fix:** open an issue first, so we can agree on the approach before you
  write it.

## Set up

Python 3.12 or newer, and Docker for the test Neo4j.

```bash
git clone https://github.com/Archolith/menhir.git
cd menhir
python -m pip install -e . --group dev
```

[README.md](README.md), under "Step by step, and working from a checkout", covers `.env` and
running a local Neo4j.

## Tests

CI runs these jobs on pull requests (`.github/workflows/tests.yml`); stdio E2E runs only on
`release/*` pull requests, nightly and by hand. A push to a pull request runs only the tests your
change can affect, on Ubuntu with Python 3.12; the merge queue runs all of them on every platform
before the change reaches `main` (see [README.md](README.md#ci-and-merging)). Run the tests that
cover your change before you push: `python scripts/select_tests.py --base origin/main` lists what CI
will pick. Before pushing, run `bash scripts/preflight.sh` (about a minute; `PYTHON=...` to pick an interpreter) to run the lint, quality-ratchet, and guard-test steps locally.

| Job | Command |
|---|---|
| lint | `pip install ruff`, then `ruff check --select F811 .` and `ruff check --select F821,ASYNC src` |
| offline | `pytest` (online tests skip themselves without `--run-online`). The two Beacon test files fail unless `MENHIR_TEST_BEACON_PYTHON` points at a Python with Beacon installed; without one, add `--deselect tests/test_beacon_e2e6.py --deselect tests/test_beacon_generation.py` |
| offline, other platforms (merge queue) | the same suite on Windows with Python 3.12 and on Ubuntu with Python 3.13 |
| online | `docker compose -f docker-compose.test.yml up -d` (a throwaway Neo4j on port 7688, the tests' default), then `pytest -m "online and not needs_llm" --run-online` |
| stdio E2E | `MENHIR_E2E=1 pytest tests/e2e`; it needs Docker and its own disposable Neo4j on port 7689 (or `MENHIR_E2E_NEO4J_URI`). See [tests/e2e/README.md](tests/e2e/README.md) |

Tests never need a paid model. Lanes that need one use a local deterministic fake.

Add or change tests with the behaviour they cover. During a pure refactor, existing tests stay
as they are; they are the proof that behaviour did not change.

## Pull requests

- One topic per pull request, against `main`. In a stretch of related work where a PR needs an
  earlier one that has not merged, stack it instead of waiting:
  - Branch from the parent PR's branch and open the PR with that branch as its base. End the
    description with `Stacked on #N; merge that first.`
  - Merge bottom-up through the merge queue. When a parent merges, retarget its children to
    `main` (`gh pr edit <child> --base main`) before queueing them.
  - Never force-push an open PR. To pick up parent changes, merge the parent branch into the
    child. After resolving a conflict between stacks, rerun `scripts/quality_ratchet.py`, the
    static guard tests and the online tests for any changed query before pushing.
  - Keep independent work off the stack: branch it from `main`.
- Commit messages use [Conventional Commits](https://www.conventionalcommits.org/): `feat:`,
  `fix:`, `refactor:`, `docs:`, `chore:`, `ci:`, `test:`.
- For a change users would notice, add a fragment `changelog.d/YYYY-MM-DD-<slug>.md` holding the
  whole entry (`## YYYY-MM-DD - <description>`, a blank line, bullets). Don't edit `CHANGELOG.md`
  itself: top-of-file edits conflict in the merge queue. `python scripts/changelog_fold.py` folds
  fragments in verbatim.
- If the change touches anything a user or an agent sees (an MCP tool, its output, agent
  instructions, setup, defaults or docs), check it against [docs/usability/](docs/usability/README.md).
- If the change adds, finds or leaves behind a feature that no supported setting turns on, list it under
  "Unwired features" in [.agent/default-off-features.md](.agent/default-off-features.md).
- While a section audit is under way, recheck the audited code your change touches in the same pull
  request: [how](.agent/audit/README.md#pull-requests-during-an-active-audit). If you can't, say so in
  the description and a maintainer will do it.
- Never commit secrets. Configuration for LLM providers, embeddings, Neo4j and auth lives in
  environment variables.
- All required CI checks must pass before a merge, on the pull request and again in the merge queue. If
  the queue finds a failure that the pull request run left out, it takes the pull request out of the
  queue; push the fix and queue it again.

[AGENTS.md](AGENTS.md) has the full repository rules, written for coding agents. The rules
apply to everyone; the steps that use the maintainer's Menhir MCP server are optional for human
contributors.

## Releases

Only the maintainer cuts releases, through `scripts/release.py`. See
[docs/runbooks/release.md](docs/runbooks/release.md).

## License

Menhir is Apache-2.0. By contributing, you agree that your contribution is licensed under the
same terms ([LICENSE](LICENSE)).
