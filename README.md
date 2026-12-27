# Invoice exception agent

This project will check supplier invoices against orders, goods receipts and contracts. When something
does not match, an AI agent will investigate and propose the correct amount, with the contract clause
it relied on. A person will approve each exception before anything is posted.

**Current stage: 2 of 4, in progress.** The agent can take one case from its PDF to a proposed amount.
It has not been scored on the full set of cases yet, and there is no approval step.

## Baseline result

| Cases | Correct amount | Correct amount, contract needed | Correct type | False alarms |
| --- | --- | --- | --- | --- |
| Development | 57/80 (71.2%) | 8/31 (25.8%) | 75/80 (93.8%) | 0/20 (0.0%) |
| Held back | 30/40 (75.0%) | 4/14 (28.6%) | 38/40 (95.0%) | 0/10 (0.0%) |

"False alarms" counts clean invoices that were flagged, so lower is better.

The baseline does not read contracts. It pays the order price for the quantity received, adds 12% VAT,
and pays no extra charges. It is usually right about what kind of mismatch it sees, but usually wrong
about the amount when a contract clause decides it. That gap is what the agent has to close.

## Running the agent on one case

```
> invoice-agent run case-001
charge Fuel surcharge   billed PHP 4,575.00   allowed PHP 4,400.00
Clause 6.3, as changed by Amendment 2
Proposed total: PHP 4,843,328.00
Model calls: 5 (10,791 tokens in, 1,771 out)
```

1. A Gemini model copies the fields from the invoice PDF. The program checks the date, amounts, item
   codes and quantities against the text of the PDF.
2. The program compares the invoice with the order, the receipt and earlier invoices. A clean invoice
   stops here.
3. If something does not match, the model searches the contract with read-only tools and names a clause.
   The program checks that the clause, dates and limit it gives are in the contract. It also checks
   that no amendment to that clause was missed.
4. The program calculates the amount. The model never does arithmetic.

If a check fails, or the model has no usable answer after 8 replies, the case goes to a person.

### First check on ten cases

I chose ten development cases before running any of them, and compared the amount, exception type,
clause and amendment with the answers.

| Run | All four correct | Model calls |
| --- | --- | --- |
| First | 8/10 | 58 |
| After one prompt change | 10/10 | 45 |
| After stricter checks from a code review | 10/10 | 50 |
| With the new contract search, and long contracts in three of the ten cases | 10/10 | 52 |

Both misses were cases that no clause covers. The model kept searching until it ran out of replies, so
they went to a person with no amount proposed. The prompt now tells it when to stop searching.

This is a check that the agent works, not a score. The prompt was changed after seeing these cases,
and all four runs use the same ten. The next step is to score the agent on all 120 cases.

## Contract search

The agent finds clauses in PostgreSQL in two ways: by the words they contain, and by their meaning,
using a small model that turns text into numbers. The two lists are merged, and a second small model
puts the best ten in order. The agent sees the first five. Both models run on your computer.

This is how often the clause that a case needs is in those five results:

| Search | Ordinary contracts | Long contracts |
| --- | --- | --- |
| Shared words (the old search) | 44/51 (86.3%) | 20/42 (47.6%) |
| Full text | 44/51 (86.3%) | 28/42 (66.7%) |
| Meaning | 41/51 (80.4%) | 32/42 (76.2%) |
| Full text and meaning, merged | 44/51 (86.3%) | 29/42 (69.0%) |
| Merged, top 10 reordered (used by the agent) | 44/51 (86.3%) | 30/42 (71.4%) |

- In long contracts, the new search finds the clause more often than the old one. In ordinary
  contracts there is no difference.
- Meaning alone did slightly better than the merged search in long contracts and slightly worse in
  ordinary ones. The gaps are two or three queries, which is too few to choose between them.
- The test uses three fixed queries for each of 31 development cases. The agent writes its own
  queries and can search again, so this does not show how often the agent finds the clause.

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

There are 57 ordinary contracts with 40 to 60 numbered clauses, and 63 long ones with 171 to 210. Most
clauses are ordinary contract text that does not affect payment. Every contract also has terms that do not decide the case, such as an expired limit or a cap
on a different charge.

Amendments at the end of each contract change a limit or a date in an earlier clause from a given
day. In 21 of the 45 contract cases, ignoring an amendment gives the wrong amount. Every contract also
has at least one amendment that makes no difference, and some amendments have not taken effect yet.

Each kind of term has six wordings in the development cases and three others in the held-back cases.
Each kind of amendment has three and two. The agent is therefore scored on sentences that were not
used to develop it.

Each case has a JSON record and an invoice PDF in one of three layouts. Answers are in a separate
folder. The same seed always produces the same cases.

## Known limits

- An invoice with a tax exemption in its contract can look clean, so the agent does not read the
  contract and misses it.
- The agent uses one contract clause per case.
- Contract search can miss the clause, most often in a long contract. The agent can search again with
  other words, but nothing tells it that a clause was missed.
- The checks prove that a clause says what the agent claims, not that it is the right clause. A person
  still has to judge that.
- An invoice that lists the same item twice goes to a person, and so does a clause with two amendments
  in effect.
- These scores do not show accuracy on real invoices.
- 40 held-back cases is a small sample, so a few cases can move a percentage a lot.
- Each case has at most one planted error. Real invoices can have several.
- The baseline reads structured JSON, not the PDFs, so reading errors are not measured yet.
- The contracts are still built from templates. Real contracts vary far more in wording and structure.
- The longest contract is about 4,200 words, so a whole contract still fits in one prompt. An agent
  that searches the contract may not beat a single prompt that contains all of it. A later step will
  compare the two.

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

The tests that need a database are skipped unless `TEST_DATABASE_URL` is set. They only need the
database from the next section:

```powershell
$env:TEST_DATABASE_URL = "postgresql://postgres:postgres@127.0.0.1:5433/postgres"
```

### Running the agent

You need Docker, and a Gemini API key from Google AI Studio, in a project with billing turned off. Put
the key in the `GEMINI_API_KEY` environment variable. Then:

```
docker compose up -d      # starts PostgreSQL and Phoenix
invoice-agent index       # stores the contracts for searching
invoice-agent run case-001
```

The first `index` downloads the two search models, about 150 MB, to `.cache/invoice-agent` in your home
folder. Set `FASTEMBED_CACHE_PATH` to use another folder. Run `index` again after `generate`.

Google may use free-tier requests to improve its products, so send only synthetic data. Replies are
saved in `.replies/`, and running the same case again uses them instead of sending new requests. The
tests use no key and no outside service.

To run the agent without a database, add `--search words`, which uses the old search.

To run the agent in Docker too, create the cases with `invoice-agent generate`, then:

```
docker compose run --rm app index
docker compose run --rm app run case-001
```

### Looking at a run

Phoenix shows each step of a run: what the model was sent, what it answered, its tokens, and every
tool call. The app in Docker sends this by itself. Otherwise, set the address first:

```powershell
$env:OTEL_EXPORTER_OTLP_ENDPOINT = "http://127.0.0.1:6006"
invoice-agent run case-001
```

Then open http://127.0.0.1:6006, choose the project `invoice-agent`, and open the trace named after the
case. Traces stay on your computer. They leave out the API key and the PDF file, but they include the
invoice fields and contract clauses.

### Measuring

`invoice-agent search-score` measures the contract search and writes `results/search.md`. It needs the
database and the index, but no key.

### Options

`generate` takes `--seed` (default 7) and `--out`. `baseline` takes `--data` and `--out`.
`run` takes `--data`, `--model` (default `gemini-3.5-flash-lite`), `--replies` and `--search`.
`index` and `search-score` take `--data`, and `search-score` also takes `--out`. `index`, `search-score`
and `run` take `--database`, or read the address from `DATABASE_URL`.
