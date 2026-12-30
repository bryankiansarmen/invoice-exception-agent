"""Measure how often a search finds the clause that a case needs. Development cases only."""

from collections.abc import Callable
from typing import get_args

from invoice_agent.base import Clause, Record
from invoice_agent.models import Answer, Case, Contract, ExceptionType
from invoice_agent.scoring import Rate, to_cell
from invoice_agent.search import Mode

METHODS = ("words", *get_args(Mode))
_LABELS = {
    "words": "Shared words (the old search)",
    "keyword": "Full text",
    "meaning": "Meaning",
    "merged": "Full text and meaning, merged",
    "reordered": "Merged, top 10 reordered (used by the agent)",
}
_LONG = 100  # Clauses. An ordinary contract has far fewer, and a long one has more.
_FOUND_WITHIN = 5

# Written before any search was measured. Changing them to raise a score would make it worthless.
_QUERIES = {
    ExceptionType.UNIT_PRICE: (
        "price increase",
        "billed unit price is higher than the purchase order price",
        "how much may the supplier raise prices",
    ),
    ExceptionType.QUANTITY: (
        "short delivery",
        "fewer units received than ordered",
        "tolerance for missing quantity",
    ),
    ExceptionType.CHARGE: (
        "{name}",
        "is {name} an allowed extra charge",
        "maximum amount for {name}",
    ),
    ExceptionType.TAX_TOTAL: (
        "VAT exemption",
        "no VAT is payable",
        "goods exempt from tax",
    ),
}


class SearchScore(Record):
    method: str
    long: bool
    found: int
    total: int


def is_long(contract: Contract) -> bool:
    return len(contract.clauses) > _LONG


def queries(case: Case, exception_type: ExceptionType) -> tuple[str, ...]:
    name = case.invoice.charges[0].description if case.invoice.charges else ""
    return tuple(query.format(name=name) for query in _QUERIES[exception_type])


def score_search(
    cases: list[Case], answers: list[Answer], search: Callable[[str, str, str], list[Clause]]
) -> list[SearchScore]:
    """`search` takes a method, a case ID and a query."""
    by_id = {case.case_id: case for case in cases}
    wanted = [a for a in answers if a.split == "dev" and a.clause_id is not None]
    if missing := [a.case_id for a in wanted if a.case_id not in by_id]:
        raise ValueError(f"Answers without a case: {', '.join(missing)}.")

    outcomes = {(method, long): [] for method in METHODS for long in (False, True)}
    for answer in wanted:
        case = by_id[answer.case_id]
        long = is_long(case.contract)
        for query in queries(case, answer.exception_type):
            for method in METHODS:
                found = search(method, case.case_id, query)[:_FOUND_WITHIN]
                outcomes[method, long].append(answer.clause_id in [c.clause_id for c in found])
    return [
        SearchScore(method=method, long=long, found=sum(results), total=len(results))
        for (method, long), results in outcomes.items()
    ]


def to_markdown(scores: list[SearchScore], seed: int) -> str:
    cells = {(s.method, s.long): to_cell(Rate(correct=s.found, total=s.total)) for s in scores}
    rows = "\n".join(
        f"| {_LABELS[method]} | {cells[method, False]} | {cells[method, True]} |"
        for method in METHODS
    )
    return f"""# Contract search

How often the clause that a case needs is in the first {_FOUND_WITHIN} results:

| Search | Ordinary contracts | Long contracts |
| --- | --- | --- |
{rows}

- Three fixed queries for each development case that needs a clause. They were written before any
  search was measured, and they are not the queries that the agent writes.
- A long contract has more than {_LONG} clauses. The two columns are different cases, so compare
  the rows with each other and not the columns.
- The held-back cases are not used here.
- The data is synthetic (seed {seed}), and the sample is small. A difference of a few queries
  does not show that one search is better than another.
"""
