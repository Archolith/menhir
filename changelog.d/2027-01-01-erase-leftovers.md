## 2027-01-01 - Erase and delete: three remaining gaps closed

- Counting and typed-value extraction now check for an erase just before each model call and each embedding request. An erase that started after the text was read stops the next request; before, the run's remaining requests were still sent and only the write was refused. A request already sent cannot be recalled, and if the provider answered it with a rate limit, the client may still repeat that one request (#1943).
- Erasing a memory that came from an approved suggestion now also erases a copy or an approval saved while the erase was starting (#2035).
- With value history turned on, deleting or erasing one memory no longer hides the surviving earlier values from history reads (#1919).
