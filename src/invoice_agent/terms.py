"""Contract terms as data, and the prose that states them.

The prose goes into a case. The data stays with the answer.
"""

from datetime import date
from typing import Annotated, Literal

from pydantic import Field

from invoice_agent.base import Clause, Record
from invoice_agent.money import format_php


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

_WORDINGS: dict[str, tuple[str, ...]] = {
    "price_increase": (
        "The Supplier may charge up to {percent} above the unit price stated in the purchase "
        "order. This applies when the invoice date falls from {start} to {end}, both days "
        "included. Any part of a unit price above that limit is not owed.",
        "From {start} through {end}, unit prices may exceed the purchase order price by no more "
        "than {percent}. The invoice date decides whether this clause applies. The Buyer owes "
        "nothing for an increase beyond this limit.",
    ),
    "permitted_charge": (
        "The Supplier may add a charge described as {description}, up to {cap} per invoice before "
        "VAT. This applies when the invoice date falls from {start} to {end}, both days included. "
        "Any amount above the cap is not owed.",
        "From {start} through {end}, one {description} charge may be billed on each invoice. The "
        "Buyer pays no more than {cap} of it, before VAT. The invoice date decides whether this "
        "clause applies.",
    ),
    "short_delivery": (
        "If the quantity received is short by no more than {percent} of the quantity ordered on "
        "that order line, the Buyer pays for the full quantity ordered. Otherwise the Buyer pays "
        "only for the quantity received. This applies when the invoice date falls from {start} "
        "to {end}, both days included.",
        "From {start} through {end}, a shortfall of at most {percent} of the ordered quantity of "
        "an item counts as full delivery, and the ordered quantity is billed. A larger shortfall "
        "is billed at the quantity received. The invoice date decides whether this clause applies.",
    ),
    "tax_exempt": (
        "Supplies under this contract are exempt from VAT when the invoice date falls from "
        "{start} to {end}, both days included. The Buyer does not owe VAT billed on such an "
        "invoice.",
        "From {start} through {end}, no VAT is due on the Supplier's invoices, and any VAT billed "
        "is to be left out of the payment. The invoice date decides whether this clause applies.",
    ),
}


def is_active(term: Term, on: date) -> bool:
    return term.start <= on <= term.end


def to_clause(term: Term) -> Clause:
    values = {"start": _format_day(term.start), "end": _format_day(term.end)}
    match term:
        case PriceIncrease() | ShortDelivery():
            values["percent"] = _format_percent(term.max_bp)
        case PermittedCharge():
            values["description"] = term.description
            values["cap"] = format_php(term.cap)
    wordings = _WORDINGS[term.kind]
    # hash() differs between runs, so the choice uses the characters of the ID instead.
    wording = wordings[sum(map(ord, term.clause_id)) % len(wordings)]
    return Clause(clause_id=term.clause_id, text=wording.format(**values))


def boilerplate(first_number: int) -> tuple[Clause, ...]:
    texts = (
        "The Buyer pays each approved invoice within 30 days of receiving it.",
        "Each party keeps the other party's business information confidential during this "
        "contract and for two years after it ends.",
        "This contract is governed by the laws of the Republic of the Philippines.",
    )
    return tuple(
        Clause(clause_id=f"{number}.1", text=text)
        for number, text in enumerate(texts, start=first_number)
    )


def _format_day(day: date) -> str:
    return f"{day.day} {day:%B %Y}"  # %-d fails on Windows


def _format_percent(bp: int) -> str:
    whole, hundredths = divmod(bp, 100)
    return f"{whole}.{hundredths:02d}".rstrip("0").rstrip(".") + "%"
