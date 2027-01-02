## 2027-01-01 - Approved suggestions write value history and can be recalled

- Approving a suggestion now updates the value history as well as the current value, and the rows stay pending until both rebuild completely (#1925).
- Approved values can now be recalled, and vectors that could not be made at approval are filled by the 60-second approvals job, including values approved before this change (#1973).
- History for values approved before this change is corrected at the subject's next value.
