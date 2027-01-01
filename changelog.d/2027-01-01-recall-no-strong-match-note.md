## 2027-01-01 - Recall says when nothing matched well

- When the reranker ran and even the best returned memory scored very low (below 0.001), recall now adds a note: "No strong match: the best result scored very low for this query, so these memories may be unrelated."
- No result is removed, moved or relabelled. In an offline check on saved benchmark questions, the best score was this low for about 85% of questions whose own memories had been taken out, and for about 7% of questions that could be answered, so the note is a hint and not proof.
- There is no note when the reranker did not run, when nothing was returned, or when recall leads with a stated value, current or for the date asked about.
