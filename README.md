# Invoice exception agent

This project will check supplier invoices against orders, goods receipts and contracts. When something
does not match, an AI agent will investigate and propose the correct amount, with the contract clause
it relied on. A person will approve each exception before anything is posted.

**Current stage: 1 of 4, test data and baseline.** The agent is not built yet. This repository has a
generator for labelled test cases and a rules-only baseline for the agent to beat.

## Baseline result

| Cases | Correct amount | Correct amount, contract needed | Correct type | False alarms |
| --- | --- | --- | --- | --- |
| Development | 57/80 (71.2%) | 8/31 (25.8%) | 75/80 (93.8%) | 0/20 (0.0%) |
| Held back | 30/40 (75.0%) | 4/14 (28.6%) | 38/40 (95.0%) | 0/10 (0.0%) |

"False alarms" counts clean invoices that were flagged, so lower is better.

The baseline does not read contracts. It pays the order price for the quantity received, adds 12% VAT,
and pays no extra charges. It is usually right about what kind of mismatch it sees, but usually wrong
about the amount when a contract clause decides it. That gap is what the agent has to close.

## The data

All data is synthetic, and the company names are invented. There are 120 cases: 30 clean invoices and
15 for each of six exception types.

| Exception type | Meaning |
| --- | --- |
| `unit_price` | The billed price differs from the order |
| `quantity` | More was billed than received |
| `charge` | The invoice adds a charge that is not on the order |
| `tax_total` | The tax or total is wrong |
| `duplicate` | The same goods were already invoiced |
| `order_number` | The order number is missing or wrong |

In 45 cases, the correct amount depends on a contract clause, such as a price increase with a limit or
a surcharge that has expired. Some of those invoices are payable exactly as billed.

Every contract also has terms that do not decide the case, such as an expired limit or a cap on a
different charge.

Each case has a JSON record and an invoice PDF in one of three layouts. Answers are in a separate
folder. The same seed always produces the same cases.

## Known limits

- These scores do not show accuracy on real invoices.
- 40 held-back cases is a small sample, so a few cases can move a percentage a lot.
- Each case has at most one planted error. Real invoices can have several.
- The baseline reads structured JSON, not the PDFs, so reading errors are not measured yet.
- Each contract term type has only two wordings. A program written for those exact sentences could
  read every clause, so beating this baseline does not prove that an AI agent is needed. The contracts
  need more varied wording before the agent is scored on them.

## Setup

Requires Python 3.12 or later. On Windows:

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev]"
```

On macOS or Linux, activate with `source .venv/bin/activate` instead.

```
invoice-agent generate    # writes 120 cases to data/
invoice-agent baseline    # scores them and writes results/
pytest
```

`generate` takes `--seed` (default 7) and `--out`. `baseline` takes `--data` and `--out`.
