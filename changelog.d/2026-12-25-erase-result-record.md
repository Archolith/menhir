## 2026-12-25 - erase replies name the erase, and its final result is saved (#895)

- Erase replies now carry the erase's id: `op_id` in REST and structured replies, `Erase id: <id>.` in the `delete_memory` text. When an erase fails or does not finish, the id is in the error message.
- Menhir saves each finished erase's final result (fixed result and reason codes only) with its journal record. Erases finished by older versions have none.
- A namespace erase that leaves content behind now fails with a message that names the erase and says it waits for an operator (`menhir saga complete-erasure`). REST answers with the code `erasure_unfinished`; before, it returned a generic server error without the id. The leftover table names are in the server log only.
