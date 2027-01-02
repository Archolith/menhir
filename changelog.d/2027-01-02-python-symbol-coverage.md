## 2027-01-02 - Python symbol coverage

- Raised the Python per-file threshold from 200 to 256 symbols, preserving whole classes. The scanner now flags actual omissions and logs how many definitions it skipped (#2055).
- The next scan refreshes stored symbol coverage even when file timestamps are unchanged.
