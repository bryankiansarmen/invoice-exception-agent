"""Compare three methods on the same cases: the rules, one prompt with the whole contract, and the
agent that searches it."""

import time
from collections import Counter
from collections.abc import Callable, Iterable
from typing import Literal, get_args

from invoice_agent.base import Clause, Record, Split
from invoice_agent.llm import Model
from invoice_agent.models import Answer, CaseRecords, ExceptionType, Prediction
from invoice_agent.run import run_case
from invoice_agent.scoring import Rate, to_cell, to_rate
from invoice_agent.search import Search

Method = Literal["rules", "prompt", "agent"]

LABELS = {
    "rules": "Rules only",
    "prompt": "One prompt, whole contract",
    "agent": "Agent with search",
}
_TITLES = {"dev": "development cases", "held_back": "held-back cases"}


class Outcome(Record):
    """What one method did with one case."""

    case_id: str
    method: Method
    exception_type: ExceptionType | None
    payable: int | None  # None if a person has to decide.
    clause_id: str | None = None
    searched: tuple[str, ...] = ()  # Every clause ID that a search returned.
    model_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0  # Model time plus search time.


class Usage(Record):
    """Means per case."""

    model_calls: float
    input_tokens: float
    output_tokens: float
    seconds: float


class MethodScore(Record):
    method: Method
    amount: Rate
    wrong_amount: int
    sent_to_person: int
    contract_amount: Rate
    exception_type: Rate
    # `correct` counts the clean invoices that were flagged, so lower is better.
    false_alarms: Rate
    clause_cited: Rate | None  # None for the rules.
    clause_found: Rate | None  # None unless the method searches.
    usage: Usage
    # Exceptions only, because clean invoices never reach the contract.
    ordinary_contract_amount: Rate
    long_contract_amount: Rate
    ordinary_input_tokens: float
    long_input_tokens: float


def from_rules(prediction: Prediction) -> Outcome:
    return Outcome(
        case_id=prediction.case_id,
        method="rules",
        exception_type=prediction.exception_type,
        payable=prediction.payable,
    )


def measure(
    case_id: str,
    method: Method,
    records: CaseRecords,
    pdf: bytes,
    model: Model,
    search: Search,
    on_trace: Callable[[str], None] | None = None,
) -> Outcome:
    """Run one case with one of the two methods that use a model."""
    searched = []
    search_seconds = 0.0

    def watched(query: str) -> list[Clause]:
        nonlocal search_seconds
        started = time.perf_counter()
        found = search(query)
        search_seconds += time.perf_counter() - started
        searched.extend(clause.clause_id for clause in found)
        return found

    used = watched if method == "agent" else None
    result = run_case(case_id, records, pdf, model, used, on_trace)
    decided = result.status != "needs_person"
    return Outcome(
        case_id=case_id,
        method=method,
        exception_type=result.exception_type,
        payable=result.settlement.payable if decided else None,
        clause_id=result.clause_id,
        searched=tuple(searched),
        model_calls=result.model_calls,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
        seconds=result.model_seconds + search_seconds,
    )


def compare(answers: list[Answer], outcomes: list[Outcome], long: set[str]) -> list[MethodScore]:
    """Score each method that has outcomes. `long` has the IDs of cases with a long contract."""
    given = {outcome.method for outcome in outcomes}
    methods = [method for method in get_args(Method) if method in given]
    _check_coverage(answers, outcomes, methods)
    by_key = {(o.method, o.case_id): o for o in outcomes}
    return [
        _score_method(method, [(a, by_key[method, a.case_id]) for a in answers], long)
        for method in methods
    ]


def to_markdown(scores: list[MethodScore], split: Split, seed: int, model: str) -> str:
    amounts = _rows(
        scores,
        lambda s: [
            to_cell(s.amount),
            str(s.wrong_amount),
            str(s.sent_to_person),
            to_cell(s.contract_amount),
            to_cell(s.exception_type),
            to_cell(s.false_alarms),
        ],
    )
    clauses = _rows(
        scores,
        lambda s: [
            _optional_cell(s.clause_cited),
            _optional_cell(s.clause_found),
            f"{s.usage.model_calls:.1f}",
            f"{s.usage.input_tokens:,.0f}",
            f"{s.usage.output_tokens:,.0f}",
            f"{s.usage.seconds:.1f}",
        ],
    )
    lengths = _rows(
        scores,
        lambda s: [
            to_cell(s.ordinary_contract_amount),
            to_cell(s.long_contract_amount),
            f"{s.ordinary_input_tokens:,.0f}",
            f"{s.long_input_tokens:,.0f}",
        ],
    )
    notes = f"""\
- The rules get the invoice as data. The other two read the PDF, which can also go wrong.
- One prompt and the agent use the same model ({model}), checks and arithmetic. Only the way they
  read the contract differs.
- "Top 5" means that at least one of the agent's searches returned the right clause.
- Each case was run once. A model can answer differently another time.
- Seconds are model time plus search time, without waiting for free limits.
- The data is synthetic (seed {seed}), and the sample is small: a few cases can move a percentage
  a lot.
"""
    if split == "dev":
        notes += """\
- The prompts were written with these cases, so the held-back score is the fairer one.
"""
    return f"""# Rules, one prompt and the agent: {_TITLES[split]}

| Method | Correct amount | Wrong amount | Sent to a person | Correct amount, contract needed \
| Correct type | False alarms |
| --- | --- | --- | --- | --- | --- | --- |
{amounts}

A case sent to a person is not a correct amount, and it is not a wrong one either. "False alarms"
counts clean invoices that were flagged or sent to a person, so lower is better.

Clauses, and the means per case:

| Method | Right clause cited | Right clause in the top 5 | Model calls | Tokens in | Tokens out \
| Seconds |
| --- | --- | --- | --- | --- | --- | --- |
{clauses}

Ordinary and long contracts, without the clean invoices:

| Method | Correct amount, contract needed: ordinary | Long | Tokens in per exception: ordinary \
| Long |
| --- | --- | --- | --- | --- |
{lengths}

{notes}"""


def _score_method(
    method: Method, pairs: list[tuple[Answer, Outcome]], long: set[str]
) -> MethodScore:
    with_clause = [(a, o) for a, o in pairs if a.clause_id is not None]
    contract = [(a, o) for a, o in pairs if a.needs_contract]
    exceptions = [(a, o) for a, o in pairs if a.exception_type is not ExceptionType.CLEAN]
    return MethodScore(
        method=method,
        amount=_amount(pairs),
        wrong_amount=sum(o.payable not in (None, a.payable) for a, o in pairs),
        sent_to_person=sum(o.payable is None for _, o in pairs),
        contract_amount=_amount(contract),
        exception_type=to_rate(a.exception_type == o.exception_type for a, o in pairs),
        false_alarms=to_rate(
            o.exception_type is not ExceptionType.CLEAN or o.payable is None
            for a, o in pairs
            if a.exception_type is ExceptionType.CLEAN
        ),
        clause_cited=(
            to_rate(a.clause_id == o.clause_id for a, o in with_clause)
            if method != "rules"
            else None
        ),
        clause_found=(
            to_rate(a.clause_id in o.searched for a, o in with_clause)
            if method == "agent"
            else None
        ),
        usage=Usage(
            **{
                name: _mean(getattr(o, name) for _, o in pairs)
                for name in ("model_calls", "input_tokens", "output_tokens", "seconds")
            }
        ),
        ordinary_contract_amount=_amount([p for p in contract if p[0].case_id not in long]),
        long_contract_amount=_amount([p for p in contract if p[0].case_id in long]),
        ordinary_input_tokens=_mean(o.input_tokens for a, o in exceptions if a.case_id not in long),
        long_input_tokens=_mean(o.input_tokens for a, o in exceptions if a.case_id in long),
    )


def _amount(pairs: list[tuple[Answer, Outcome]]) -> Rate:
    return to_rate(a.payable == o.payable for a, o in pairs)


def _mean(values: Iterable[float]) -> float:
    found = list(values)
    return sum(found) / len(found) if found else 0.0


def _check_coverage(answers: list[Answer], outcomes: list[Outcome], methods: list[Method]) -> None:
    expected = Counter((a.case_id, method) for a in answers for method in methods)
    given = Counter((o.case_id, o.method) for o in outcomes)
    wrong = sorted(key for key in expected.keys() | given.keys() if expected[key] != given[key])
    if wrong:
        found = ", ".join(f"{case_id} with {method}" for case_id, method in wrong)
        raise ValueError(f"Each method needs one outcome for each case. Check {found}.")


def _optional_cell(rate: Rate | None) -> str:
    return to_cell(rate) if rate else "n/a"


def _rows(scores: list[MethodScore], cells: Callable[[MethodScore], list[str]]) -> str:
    return "\n".join(f"| {' | '.join([LABELS[s.method], *cells(s)])} |" for s in scores)
