## 2026-12-24 - people named in one memory get merge suggestions

- With `MENHIR_IDENTITY_MATCH` on, people first named in the same memory (two spellings of one name, say) are now compared with each other, and a merge suggestion (`p`) is recorded on the later one.
- `same_memory_match` in `domain/identity_match.py` requires a similar name: a shared role or an overlapping summary alone never counts as one person, and numbered labels ("Student 1" / "Student 2") are not paired. It only adds suggestions, changing no resolution, score or band, and does nothing while `MENHIR_IDENTITY_MATCH` is off (default).
