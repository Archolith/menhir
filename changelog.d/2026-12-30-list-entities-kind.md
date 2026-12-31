## 2026-12-30 - `list_entities` finds entities when you filter by kind

`list_entities(kind="Person")` always returned an empty list, because kinds are stored in lowercase and the filter compared them with the capitalised name. The filter now matches the stored form (#1910).
