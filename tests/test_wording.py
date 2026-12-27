import re

import pytest

from invoice_agent.wording import AMENDMENTS, FILLER, SCHEDULES, STANDING, TERMS


@pytest.mark.parametrize("kind", TERMS)
def test_held_back_wordings_never_appear_in_development(kind):
    assert len(set(TERMS[kind]["dev"])) == 6 and len(set(TERMS[kind]["held_back"])) == 3
    assert not set(TERMS[kind]["dev"]) & set(TERMS[kind]["held_back"])


@pytest.mark.parametrize("change", ["start", "end", "max_bp", "cap"])
def test_held_back_amendment_wordings_never_appear_in_development(change):
    dev, held_back = AMENDMENTS[change]["dev"], AMENDMENTS[change]["held_back"]
    assert len(set(dev)) == 3 and len(set(held_back)) == 2
    assert not set(dev) & set(held_back)


def test_filler_is_varied_and_never_sets_an_amount():
    assert len(set(FILLER)) == len(FILLER) >= 60
    for text in FILLER:
        assert not re.search(r"%|percent|PHP|exempt|payable", text, re.IGNORECASE), text


def test_schedules_never_set_an_amount():
    assert len(set(SCHEDULES)) == len(SCHEDULES) == 13
    for text in SCHEDULES:
        assert text.count("{product}") == 1
        assert not re.search(r"%|percent|PHP|exempt|payable", text, re.IGNORECASE), text


def test_a_fair_share_of_filler_looks_relevant():
    close = [t for t in FILLER if re.search(r"price|freight|deliver|VAT|short|charge", t, re.I)]
    assert len(close) >= 20


def test_standing_clauses_state_what_is_owed_by_default():
    assert len(set(STANDING)) == 4
    (default,) = [t for t in STANDING if "purchase order" in t]
    assert "quantity received" in default and "12% VAT" in default and "no other charge" in default
