# Rules, one prompt and the agent: development cases

| Method | Correct amount | Wrong amount | Sent to a person | Correct amount, contract needed | Correct type | False alarms |
| --- | --- | --- | --- | --- | --- | --- |
| Rules only | 57/80 (71.2%) | 23 | 0 | 8/31 (25.8%) | 75/80 (93.8%) | 0/20 (0.0%) |
| One prompt, whole contract | 68/80 (85.0%) | 12 | 0 | 19/31 (61.3%) | 75/80 (93.8%) | 0/20 (0.0%) |
| Agent with search | 69/80 (86.2%) | 5 | 6 | 24/31 (77.4%) | 75/80 (93.8%) | 0/20 (0.0%) |

A case sent to a person is not a correct amount, and it is not a wrong one either. "False alarms"
counts clean invoices that were flagged or sent to a person, so lower is better.

Clauses, and the means per case:

| Method | Right clause cited | Right clause in the top 5 | Model calls | Tokens in | Tokens out | Seconds |
| --- | --- | --- | --- | --- | --- | --- |
| Rules only | n/a | n/a | 0.0 | 0 | 0 | 0.0 |
| One prompt, whole contract | 15/31 (48.4%) | n/a | 1.7 | 4,319 | 1,222 | 5.6 |
| Agent with search | 24/31 (77.4%) | 26/31 (83.9%) | 4.5 | 9,691 | 1,024 | 14.5 |

Ordinary and long contracts, without the clean invoices:

| Method | Correct amount, contract needed: ordinary | Long | Tokens in per exception: ordinary | Long |
| --- | --- | --- | --- | --- |
| Rules only | 3/17 (17.6%) | 5/14 (35.7%) | 0 | 0 |
| One prompt, whole contract | 8/17 (47.1%) | 11/14 (78.6%) | 3,087 | 8,028 |
| Agent with search | 14/17 (82.4%) | 10/14 (71.4%) | 11,311 | 14,128 |

- The rules get the invoice as data. The other two read the PDF, which can also go wrong.
- One prompt and the agent use the same model (gemini-3.5-flash-lite), checks and arithmetic. Only the way they
  read the contract differs.
- "Top 5" means that at least one of the agent's searches returned the right clause.
- Each case was run once. A model can answer differently another time.
- Seconds are model time plus search time, without waiting for free limits.
- The data is synthetic (seed 7), and the sample is small: a few cases can move a percentage
  a lot.
- The prompts were written with these cases, so the held-back score is the fairer one.
