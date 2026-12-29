# Moving a library or database to a new major version

Use this before writing any migration, converter, compatibility branch or "moving from an older
version" document for a dependency (Neo4j, FalkorDB, the Graphiti fork, a stored file format).

## 1. Did a release ever ship the old version?

Stored data only needs a migration if somebody could have created it with a published release.
Check that first. Merged to `main` is not shipped.

List what each release depended on. A dependency can be a Python package or a container image, so
search both, using every name it goes by:

```bash
git fetch --tags
for t in $(git tag --sort=creatordate); do
  git grep -nE '<package or image name>' "$t" -- pyproject.toml '*.yml' '*.yaml'
done
gh api --paginate repos/Archolith/menhir/releases --jq '.[].tag_name'
```

For a hit, read the line. A mention in a comment or in research notes is not a dependency.

| Result | What to do |
| --- | --- |
| No release shipped it | No migration, converter or upgrade document. Delete the old-version code. |
| A release shipped it, and it stores data | Write a one-way migration: section 2. |
| A release shipped it, but it stores nothing | Bump the pin. No migration. |

The old version is the one in the last release, not the one on `main`. Pins that only `main` used
can be skipped.

If a maintainer's own database, a test fixture or a preview user needs the old version, that is a
one-off conversion for that data, not a product migration.

## 2. When a migration is needed

- One way only. Tell the user to back up first. Do not keep code that runs on both versions.
- Test it on a database created by the last release, then upgraded. Test a new database as well:
  the two can differ in defaults such as constraint names and store format.
- Say what a user has to do in `docs/post-install.md` and in the changelog fragment.

## 3. In every case

- Opening data from an unsupported version must fail with a clear error and leave the data
  unchanged. Test this.
- Record the answer from section 1 in the plan and the PR: the releases checked, the version they
  shipped, and the decision.

## Checks on record

| Date | Dependency | Shipped in a release? | Decision |
| --- | --- | --- | --- |
| 2026-12-28 | Neo4j 5 | Yes, every release from v0.2.0 to v0.3.22 | One-way upgrade to 2026.11, backup first |
| 2026-12-28 | FalkorDB (`falkordblite`) | No, none from v0.2.0 to v0.3.22 or in client-v0.1.0 | No migration |
