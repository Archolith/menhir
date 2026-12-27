## 2026-12-26 - a release needs a complete test run on its exact commit

- The release script and both publish workflows now check that the whole test suite ran and passed on the tagged commit. Before, a green nightly run or a manual `e2e_only` run, which run only `stdio-e2e`, could pass for a full test run.
- When no complete run exists, the refusal names what was missing and the command that starts one.
