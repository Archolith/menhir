## 2026-12-24 - delete_namespace refuses a name with spaces around it (#1548)

- `delete_namespace(" ns-a ")` counted a namespace that does not exist, so the `max_nodes` limit passed, and the erase then trimmed the name and ran on `ns-a`. A name with spaces or line breaks around it is now refused before anything is counted or deleted, with or without `force` or `dry_run`, and the error suggests the trimmed name. REST answers 400.
