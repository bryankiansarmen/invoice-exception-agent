# Rules, one prompt and the agent: held-back cases

| Method | Correct amount | Wrong amount | Sent to a person | Correct amount, contract needed | Correct type | False alarms |
| --- | --- | --- | --- | --- | --- | --- |
| Rules only | 30/40 (75.0%) | 10 | 0 | 4/14 (28.6%) | 38/40 (95.0%) | 0/10 (0.0%) |
| One prompt, whole contract | 37/40 (92.5%) | 2 | 1 | 11/14 (78.6%) | 38/40 (95.0%) | 0/10 (0.0%) |
| Agent with search | 33/40 (82.5%) | 3 | 4 | 10/14 (71.4%) | 38/40 (95.0%) | 0/10 (0.0%) |

A case sent to a person is not a correct amount, and it is not a wrong one either. "False alarms"
counts clean invoices that were flagged or sent to a person, so lower is better.

Clauses, and the means per case:

| Method | Right clause cited | Right clause in the top 5 | Model calls | Tokens in | Tokens out | Seconds |
| --- | --- | --- | --- | --- | --- | --- |
| Rules only | n/a | n/a | 0.0 | 0 | 0 | 0.0 |
| One prompt, whole contract | 11/14 (78.6%) | n/a | 1.7 | 4,205 | 1,246 | 7.4 |
| Agent with search | 10/14 (71.4%) | 11/14 (78.6%) | 4.8 | 10,589 | 968 | 17.7 |

Ordinary and long contracts, without the clean invoices:

| Method | Correct amount, contract needed: ordinary | Long | Tokens in per exception: ordinary | Long |
| --- | --- | --- | --- | --- |
| Rules only | 4/6 (66.7%) | 0/8 (0.0%) | 0 | 0 |
| One prompt, whole contract | 6/6 (100.0%) | 5/8 (62.5%) | 3,326 | 6,791 |
| Agent with search | 6/6 (100.0%) | 4/8 (50.0%) | 13,294 | 14,333 |

- The rules get the invoice as data. The other two read the PDF, which can also go wrong.
- One prompt and the agent use the same model (gemini-3.5-flash-lite), checks and arithmetic. Only the way they
  read the contract differs.
- "Top 5" means that at least one of the agent's searches returned the right clause.
- Each case was run once. A model can answer differently another time.
- Seconds are model time plus search time, without waiting for free limits.
- The data is synthetic (seed 7), and the sample is small: a few cases can move a percentage
  a lot.
