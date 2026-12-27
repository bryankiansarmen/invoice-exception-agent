"""Contract terms as data, and the prose that states them.

The prose goes into a case. The data stays with the answer.
"""

from datetime import date
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from invoice_agent.base import Clause, Record, Split
from invoice_agent.money import format_php
from invoice_agent.wording import AMENDMENTS, TERMS


class _DatedTerm(Record):
    clause_id: str
    start: date
    end: date


class PriceIncrease(_DatedTerm):
    kind: Literal["price_increase"] = "price_increase"
    max_bp: int


class PermittedCharge(_DatedTerm):
    kind: Literal["permitted_charge"] = "permitted_charge"
    description: str
    cap: int


class ShortDelivery(_DatedTerm):
    """The ordered quantity is owed if the shortfall is at most `max_bp` of it."""

    kind: Literal["short_delivery"] = "short_delivery"
    max_bp: int


class TaxExempt(_DatedTerm):
    kind: Literal["tax_exempt"] = "tax_exempt"


Term = Annotated[
    PriceIncrease | PermittedCharge | ShortDelivery | TaxExempt, Field(discriminator="kind")
]


_CHANGES = ("start", "end", "max_bp", "cap")


class Amendment(Record):
    """Changes one value of the clause `target`, for invoices dated `effective` or later."""

    clause_id: str
    target: str
    effective: date
    start: date | None = None
    end: date | None = None
    max_bp: int | None = None
    cap: int | None = None

    @model_validator(mode="after")
    def _changes_one_value(self) -> Self:
        if sum(getattr(self, name) is not None for name in _CHANGES) != 1:
            raise ValueError(f"an amendment sets exactly one of {', '.join(_CHANGES)}")
        return self

    @property
    def change(self) -> tuple[str, date | int]:
        """The name of the value that changes, and what it becomes."""
        return next((n, getattr(self, n)) for n in _CHANGES if getattr(self, n) is not None)


def amend(term: Term, amendments: tuple[Amendment, ...], on: date) -> Term:
    """The term as it stands on that day."""
    for amendment in sorted(amendments, key=lambda a: a.effective):
        if amendment.target == term.clause_id and amendment.effective <= on:
            name, value = amendment.change
            term = term.model_copy(update={name: value})
    return term


def is_active(term: Term, on: date) -> bool:
    return term.start <= on <= term.end


def to_clause(term: Term, split: Split) -> Clause:
    values = _dates("start", term.start) | _dates("end", term.end)
    match term:
        case PriceIncrease() | ShortDelivery():
            values |= _percents(term.max_bp)
        case PermittedCharge():
            values |= {"description": term.description, "cap": format_php(term.cap)}
    return Clause(
        clause_id=term.clause_id,
        text=_pick(TERMS[term.kind][split], term.clause_id).format(**values),
    )


def amendment_clause(amendment: Amendment, split: Split) -> Clause:
    name, value = amendment.change
    values = _dates("effective", amendment.effective) | {
        "number": amendment.clause_id.removeprefix("A").partition(".")[0],
        "target": amendment.target,
    }
    match name:
        case "max_bp":
            values |= _percents(value)
        case "cap":
            values["cap"] = format_php(value)
        case _:
            values |= _dates(name, value)
    return Clause(
        clause_id=amendment.clause_id,
        text=_pick(AMENDMENTS[name][split], amendment.clause_id).format(**values),
    )


def _pick(wordings: tuple[str, ...], clause_id: str) -> str:
    # hash() differs between runs, so the choice uses the characters of the ID instead.
    return wordings[sum(map(ord, clause_id)) % len(wordings)]


def _dates(name: str, day: date) -> dict[str, str]:
    # %-d fails on Windows
    return {name: f"{day.day} {day:%B %Y}", f"{name}_us": f"{day:%B} {day.day}, {day.year}"}


def _percents(bp: int) -> dict[str, str]:
    number = _format_percent(bp)
    return {"percent": f"{number}%", "percent_words": f"{number} percent"}


def _format_percent(bp: int) -> str:
    whole, hundredths = divmod(bp, 100)
    return f"{whole}.{hundredths:02d}".rstrip("0").rstrip(".")
