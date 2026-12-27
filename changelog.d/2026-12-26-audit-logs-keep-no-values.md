## 2026-12-26 - Audit logs keep no memory values or text (#942)

- The two optional audit logs (consolidation audit and recall audit, phases `consolidation_audit`
  and `recall_audit` in `lifecycle_events`) no longer store memory values or text from memories: no
  values, attribute names, scopes, units, source-derived times, vote labels, view keys or exception
  messages.
- They keep ids (assertion ids, View uuids), counts, outcomes, fixed reason codes and exception
  class names. They also keep the namespace and a hashed query reference.
- So the logs no longer show which value was accepted or rejected. On the first open with this
  version, details already saved in both logs are cleared once, and Menhir cannot show them again.
  Their bytes normally leave the database file straight away. If another process is reading the file
  at that moment, they stay until a later SQLite checkpoint. Copies in backups made earlier are not
  touched.
