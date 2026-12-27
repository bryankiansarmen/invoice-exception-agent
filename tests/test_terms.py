from datetime import date

import pytest

from invoice_agent.terms import (
    PermittedCharge,
    PriceIncrease,
    ShortDelivery,
    TaxExempt,
    boilerplate,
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


def test_clause_states_every_value_in_the_term():
    clause = to_clause(INCREASE)
    assert clause.clause_id == "4.2"
    for expected in ("10%", "1 July 2026", "31 December 2026", "invoice date"):
        assert expected in clause.text


def test_charge_clause_states_cap_before_tax():
    term = PermittedCharge(
        clause_id="5.1", description="Freight", cap=250_000, start=START, end=END
    )
    text = to_clause(term).text
    assert "PHP 2,500.00" in text and "Freight" in text and "before VAT" in text


@pytest.mark.parametrize(
    "kind, fields, stated",
    [
        (PriceIncrease, {"max_bp": 850}, ["8.5%"]),
        (
            PermittedCharge,
            {"description": "Freight", "cap": 250_000},
            ["Freight", "PHP 2,500.00", "before VAT"],
        ),
        (ShortDelivery, {"max_bp": 500}, ["5%"]),
        (TaxExempt, {}, ["VAT"]),
    ],
)
def test_every_wording_states_the_values_and_the_invoice_date_rule(kind, fields, stated):
    texts = set()
    for number in range(1, 10):
        term = kind(clause_id=f"4.{number}", start=START, end=END, **fields)
        text = to_clause(term).text
        for expected in [*stated, "1 July 2026", "31 December 2026", "invoice date"]:
            assert expected in text
        texts.add(text)
    assert len(texts) >= 2


def test_boilerplate_is_three_separately_numbered_clauses():
    assert [c.clause_id for c in boilerplate(6)] == ["6.1", "7.1", "8.1"]
