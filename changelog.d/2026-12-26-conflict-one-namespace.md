## 2026-12-26 - Resolving a conflict stays inside one namespace

- `resolve_conflict` now refuses a conflict group whose memories are in more than one namespace,
  unless the call names one. Before, it could change memories in a namespace the caller never
  mentioned, and only the kept memory's namespace was checked for an erase in progress. The refusal
  lists the namespaces; call again with `namespace` set to one of them and only its members change.
  Where a namespace has only one member, only `keep_both` can resolve it.
  Groups inside one namespace, which is every group Menhir creates today, work as before (#1346).
