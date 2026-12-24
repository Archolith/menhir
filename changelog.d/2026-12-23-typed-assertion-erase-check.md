## 2026-12-23 - typed assertions respect erases (ADR 0028 step 3)

- A typed assertion read from text before an erase is no longer stored after that erase starts, including when the erase has already finished. This covers the scalar and counting lanes, the pending-binding repair and the fold-flag replay script.
- A namespace with an erase running is skipped before any model call. A namespace whose write is refused keeps its reading cursor, retires no earlier readings and is read again by a later run; other namespaces and the repair passes continue.
- A reading grounded on an item that carries an erasure marker is skipped on its own; the rest of its page is stored.
- Consolidation results report `scalar_namespaces_erase_refused` and `counting_namespaces_erase_refused`, and the pending-binding repair summary reports `refused`.
- Any erase that starts or finishes in a namespace while a page is being read makes that page be read again, which spends those model calls a second time.
