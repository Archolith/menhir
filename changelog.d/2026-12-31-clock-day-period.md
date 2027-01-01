## 2026-12-31 - Preserve the day period of quoted clock times

- "7:30 in the evening" is stored as 19:30, not 07:30 (#1952). A period in "in the evening" is about the clock itself and decides the half of the day.
- Other day periods next to a clock ("every evening", "tonight", "at night", "on Friday evening", "tomorrow evening at ...") move it to the matching half of the day, unless the model reads the quoted digits as they are: "I set my alarm for 6:30 every night" stays 06:30.
- A zero-padded clock such as "07:30 tonight" moves only when the model agrees. Times with no period, or with am or pm, are read as before.
- Times that were already stored wrong are not corrected by this change.
