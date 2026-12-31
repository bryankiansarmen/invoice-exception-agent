"""Compare predictions with answers and show the result as a table."""

from collections import Counter
from collections.abc import Iterable

from invoice_agent.base import Record
from invoice_agent.models import Answer, ExceptionType, Prediction

SPLITS = ("dev", "held_back")
_SPLIT_LABELS = {"dev": "Development", "held_back": "Held back"}


class Rate(Record):
    correct: int
    total: int


class Scores(Record):
    amount: Rate
    contract_amount: Rate
    exception_type: Rate
    # `correct` counts the clean invoices that were flagged, so lower is better.
    false_alarms: Rate


def score(answers: list[Answer], predictions: list[Prediction]) -> dict[str, Scores]:
    _check_ids(answers, predictions)
    by_id = {p.case_id: p for p in predictions}
    pairs = [(answer, by_id[answer.case_id]) for answer in answers]
    return {split: _score_split([p for p in pairs if p[0].split == split]) for split in SPLITS}


def to_markdown(scores: dict[str, Scores], seed: int) -> str:
    rows = "\n".join(
        f"| {_SPLIT_LABELS[split]} | {to_cell(s.amount)} | {to_cell(s.contract_amount)} "
        f"| {to_cell(s.exception_type)} | {to_cell(s.false_alarms)} |"
        for split, s in scores.items()
    )
    held_back = scores["held_back"].amount.total
    return f"""# Rules-only baseline

| Cases | Correct amount | Correct amount, contract needed | Correct type | False alarms |
| --- | --- | --- | --- | --- |
{rows}

"False alarms" counts clean invoices that were flagged, so lower is better.

- The baseline does not read contracts. It pays the order price for the quantity received, adds
  12% VAT, and pays no extra charges.
- The data is synthetic (seed {seed}). These scores do not show accuracy on real invoices.
- {held_back} held-back cases is a small sample, so a few cases can move a percentage a lot.
"""


def _score_split(pairs: list[tuple[Answer, Prediction]]) -> Scores:
    return Scores(
        amount=to_rate(a.payable == p.payable for a, p in pairs),
        contract_amount=to_rate(a.payable == p.payable for a, p in pairs if a.needs_contract),
        exception_type=to_rate(a.exception_type == p.exception_type for a, p in pairs),
        false_alarms=to_rate(
            p.exception_type is not ExceptionType.CLEAN
            for a, p in pairs
            if a.exception_type is ExceptionType.CLEAN
        ),
    )


def to_rate(outcomes: Iterable[bool]) -> Rate:
    results = list(outcomes)
    return Rate(correct=sum(results), total=len(results))


def _check_ids(answers: list[Answer], predictions: list[Prediction]) -> None:
    expected = Counter(a.case_id for a in answers)
    given = Counter(p.case_id for p in predictions)
    problems = {
        "missing": expected.keys() - given.keys(),
        "extra": given.keys() - expected.keys(),
        "repeated": {i for ids in (expected, given) for i, count in ids.items() if count > 1},
    }
    found = [f"{name}: {', '.join(sorted(ids))}" for name, ids in problems.items() if ids]
    if found:
        raise ValueError(f"Predictions do not match the answers ({'; '.join(found)}).")


def to_cell(rate: Rate) -> str:
    percent = f"{rate.correct / rate.total:.1%}" if rate.total else "n/a"
    return f"{rate.correct}/{rate.total} ({percent})"


def to_checks(answer: Answer, payable: int | None, clause_id: str | None) -> dict[str, bool]:
    """How one case went. There is no amount if a person has to decide."""
    checks = {"amount_correct": payable == answer.payable, "sent_to_person": payable is None}
    # As in the table: only cases that have a clause to cite.
    if answer.clause_id is not None:
        checks["clause_correct"] = clause_id == answer.clause_id
    return checks
