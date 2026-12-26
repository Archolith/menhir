## 2026-12-26 - Negated yes/no facts are read correctly (#1505, #1506)

- "I have not", "I have no" and "she has never" no longer count as a yes, so the correct "no"
  is kept.
- A yes/no fact named by several words is stored as yes only if none of them is negated or hedged
  ("I have cats but no allergy" is not a cat allergy).
- The check that recognises a memory stating an outdated value follows the same rule.
