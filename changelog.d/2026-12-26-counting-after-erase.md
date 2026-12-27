## 2026-12-26 - Counts stay right after an erase meets a counting-version change

- After erasing a memory while the counting version was changing, one event could be counted twice. The next counting pass now repairs the double count and keeps the earlier reading; that repair needs no model call.
- An item could also stay uncounted because it was never decided again. The next counting pass now decides items like that again.
