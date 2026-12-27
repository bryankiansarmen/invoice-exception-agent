# Rules-only baseline

| Cases | Correct amount | Correct amount, contract needed | Correct type | False alarms |
| --- | --- | --- | --- | --- |
| Development | 57/80 (71.2%) | 8/31 (25.8%) | 75/80 (93.8%) | 0/20 (0.0%) |
| Held back | 30/40 (75.0%) | 4/14 (28.6%) | 38/40 (95.0%) | 0/10 (0.0%) |

"False alarms" counts clean invoices that were flagged, so lower is better.

- The baseline does not read contracts. It pays the order price for the quantity received, adds
  12% VAT, and pays no extra charges.
- The data is synthetic (seed 7). These scores do not show accuracy on real invoices.
- 40 held-back cases is a small sample, so a few cases can move a percentage a lot.
