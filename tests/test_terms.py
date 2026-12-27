import re
from datetime import date

import pytest
from pydantic import ValidationError

from invoice_agent.terms import (
    Amendment,
    PermittedCharge,
    PriceIncrease,
    ShortDelivery,
    TaxExempt,
    amend,
    amendment_clause,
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


LOWERED = Amendment(clause_id="A2.1", target="4.2", effective=date(2026, 9, 1), max_bp=500)


@pytest.mark.parametrize(
    "day, max_bp",
    [(date(2026, 8, 31), 1000), (date(2026, 9, 1), 500), (date(2026, 9, 2), 500)],
)
def test_amendment_applies_from_its_first_day(day, max_bp):
    assert amend(INCREASE, (LOWERED,), day) == INCREASE.model_copy(update={"max_bp": max_bp})


def test_the_latest_amendment_wins_whatever_the_order_given():
    later = LOWERED.model_copy(
        update={"clause_id": "A3.1", "effective": date(2026, 10, 1), "max_bp": 300}
    )
    assert amend(INCREASE, (later, LOWERED), date(2026, 11, 1)).max_bp == 300


def test_amendment_to_another_clause_changes_nothing():
    other = LOWERED.model_copy(update={"target": "9.9"})
    assert amend(INCREASE, (other,), END) == INCREASE


@pytest.mark.parametrize("changes", [{}, {"max_bp": 500, "end": END}])
def test_amendment_changes_exactly_one_value(changes):
    with pytest.raises(ValidationError):
        Amendment(clause_id="A1.1", target="4.2", effective=START, **changes)


@pytest.mark.parametrize("split, wordings", [("dev", 3), ("held_back", 2)])
@pytest.mark.parametrize(
    "change, stated",
    [
        ({"max_bp": 500}, r"\b5(%| percent)"),
        ({"cap": 250_000}, r"PHP 2,500\.00 before VAT"),
        ({"start": date(2026, 10, 5)}, r"(5 October|October 5,) 2026"),
        ({"end": date(2026, 11, 6)}, r"(6 November|November 6,) 2026"),
    ],
)
def test_every_amendment_wording_names_its_target_first_day_and_new_value(
    change, stated, split, wordings
):
    texts = set()
    for number in range(1, 10):
        amendment = Amendment(
            clause_id=f"A{number}.1", target="14.2", effective=date(2026, 9, 1), **change
        )
        clause = amendment_clause(amendment, split)
        assert clause.clause_id == amendment.clause_id
        assert f"Amendment {number}" in clause.text
        for expected in (stated, r"[Cc]lause 14\.2", r"(1 September|September 1,) 2026"):
            assert re.search(expected, clause.text), clause.text
        assert "invoice date" in clause.text and "{" not in clause.text
        texts.add(clause.text.replace(f"Amendment {number}", ""))
    assert len(texts) == wordings
