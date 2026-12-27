# Contract search

How often the clause that a case needs is in the first 5 results:

| Search | Ordinary contracts | Long contracts |
| --- | --- | --- |
| Shared words (the old search) | 44/51 (86.3%) | 20/42 (47.6%) |
| Full text | 44/51 (86.3%) | 28/42 (66.7%) |
| Meaning | 41/51 (80.4%) | 32/42 (76.2%) |
| Full text and meaning, merged | 44/51 (86.3%) | 29/42 (69.0%) |
| Merged, top 10 reordered (used by the agent) | 44/51 (86.3%) | 30/42 (71.4%) |

- Three fixed queries for each development case that needs a clause. They were written before any
  search was measured, and they are not the queries that the agent writes.
- A long contract has more than 100 clauses. The two columns are different cases, so compare
  the rows with each other and not the columns.
- The held-back cases are not used here.
- The data is synthetic (seed 7), and the sample is small. A difference of a few queries
  does not show that one search is better than another.
