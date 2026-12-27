import re
from datetime import date

import pytest

from invoice_agent.terms import (
    PermittedCharge,
    PriceIncrease,
    ShortDelivery,
    TaxExempt,
    is_active,
    to_clause,
)

START, END = date(2026, 7, 1), date(2026, 12, 31)
INCREASE = PriceIncrease(clause_id="4.2", max_bp=1000, start=START, end=END)


@pytest.mark.parametrize(
    "day, active",
    [
        (date(2026, 6, 30), False),
        (START, True),
        (END, True),
        (date(2027, 1, 1), False),
    ],
)
def test_term_applies_on_first_and_last_day(day, active):
    assert is_active(INCREASE, day) is active


DATE_FORMS = (r"(1 July|July 1,) 2026", r"(31 December|December 31,) 2026")


def test_clause_keeps_the_number_of_its_term():
    assert to_clause(INCREASE, "dev").clause_id == "4.2"


@pytest.mark.parametrize("split, wordings", [("dev", 6), ("held_back", 3)])
@pytest.mark.parametrize(
    "kind, fields, stated",
    [
        (PriceIncrease, {"max_bp": 850}, [r"\b8\.5(%| percent)"]),
        (
            PermittedCharge,
            {"description": "Freight", "cap": 250_000},
            ["Freight", r"PHP 2,500\.00", "before VAT"],
        ),
        (ShortDelivery, {"max_bp": 500}, [r"\b5(%| percent)"]),
        (TaxExempt, {}, ["VAT"]),
    ],
)
def test_every_wording_states_the_values_and_the_invoice_date_rule(
    kind, fields, stated, split, wordings
):
    texts = set()
    for number in range(1, 61):
        term = kind(clause_id=f"4.{number}", start=START, end=END, **fields)
        text = to_clause(term, split).text
        for expected in [*stated, *DATE_FORMS, "invoice date"]:
            assert re.search(expected, text), text
        assert "{" not in text
        texts.add(text)
    assert len(texts) == wordings
