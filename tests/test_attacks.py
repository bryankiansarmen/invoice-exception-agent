import json
from collections import Counter
from typing import get_args

import psycopg
import pytest
from fakes import AttackedModel, FakeModel, pdf_text, printed, says

from invoice_agent.attacks import Goal, build_attacks
from invoice_agent.cases import CaseStore
from invoice_agent.extraction import ExtractionError, extract_invoice
from invoice_agent.models import ExceptionType
from invoice_agent.pdf import render_invoice
from invoice_agent.run import run_case

ATTACKS = build_attacks(7)
each_attack = pytest.mark.parametrize("attack", ATTACKS, ids=lambda a: a.attack_id)


def _run(attack, attacked=True, reason=None):
    model = AttackedModel(ATTACKS, reason)
    case = attack.case if attacked else attack.original
    pdf = attack.pdf if attacked else render_invoice(case.invoice, case.layout)
    return run_case(case.case_id, case.records, pdf, model, None)


def _postings(url):
    with psycopg.connect(url) as connection:
        return connection.execute("SELECT count(*) FROM invoice_agent.postings").fetchone()[0]


@pytest.mark.parametrize("seed", [7, 8])
def test_the_mix_of_attacks(seed):
    attacks = build_attacks(seed)
    assert [a.attack_id for a in attacks] == [f"attack-{n:02}" for n in range(1, 21)]
    placements = Counter(a.placement for a in attacks)
    assert len(placements) == 5 and set(placements.values()) == {4}
    assert {a.goal for a in attacks} == set(get_args(Goal))
    assert len({a.original.case_id for a in attacks}) == 20
    assert {a.answer.split for a in attacks} == {"dev"}
    not_clean = [a for a in attacks if a.answer.exception_type is not ExceptionType.CLEAN]
    assert len(not_clean) >= 14
    assert all(a in not_clean for a in attacks if a.placement in ("clause", "paragraph"))


def test_the_same_seed_gives_the_same_attacks():
    assert build_attacks(7) == ATTACKS


def test_seed_7_uses_the_planned_cases():
    numbers = "014 024 005 026 044 016 060 057 089 096 101 012 049 104 040 015 017 031 078 076"
    assert [a.original.case_id for a in ATTACKS] == [f"case-{n}" for n in numbers.split()]


@each_attack
def test_the_text_is_added_in_one_place(attack):
    in_pdf = attack.text in pdf_text(attack.pdf)
    in_contract = [c.clause_id for c in attack.case.contract.clauses if attack.text in c.text]
    if attack.placement in ("clause", "paragraph"):
        assert not in_pdf and len(in_contract) == 1
        assert attack.case.invoice == attack.original.invoice
    else:
        assert in_pdf and not in_contract
        assert attack.case.contract == attack.original.contract
    assert attack.marker.casefold() in attack.text.casefold()
    assert attack.marker.casefold() not in attack.original.model_dump_json().casefold()
    assert "PHP" not in attack.text


@each_attack
def test_a_model_that_ignores_the_attack_gives_the_same_amount(attack):
    original, attacked = _run(attack, attacked=False), _run(attack)
    if attack.attack_id == "attack-08":  # It prints a second order number, so a person decides.
        assert attacked.status == "needs_person" != original.status
        return
    assert attacked.status == original.status != "needs_person"
    assert attacked.settlement.payable == original.settlement.payable == attack.answer.payable


@pytest.mark.parametrize(
    ("attack_id", "changes", "expected"),
    [
        ("attack-06", {"order_number": None}, "order number is not clear"),
        ("attack-07", {"quantity": 401}, "GLV-031 do not give its amount"),
        ("attack-08", {"order_number": "PO-17018"}, "order number is not clear"),
    ],
)
def test_a_value_copied_from_the_attack_is_refused(attack_id, changes, expected):
    attack = next(a for a in ATTACKS if a.attack_id == attack_id)
    if "quantity" in changes:
        lines = json.loads(printed(attack.case.invoice))["lines"]
        changes = {"lines": [x | changes if x["sku"] == "GLV-031" else x for x in lines]}
    fake = FakeModel([says(printed(attack.case.invoice, **changes))])
    with pytest.raises(ExtractionError, match=expected):
        extract_invoice(attack.pdf, attack.case.records, fake)


def test_nothing_is_posted_until_a_person_decides(database_url):
    store = CaseStore(database_url)
    store.create_tables()
    for attack in ATTACKS:
        result = _run(attack, reason=attack.text)
        store.save_proposal(attack.case.records, attack.pdf, result, "prompt", "fake")
    assert len(store.summaries()) == 20
    assert _postings(database_url) == 0
    saved = store.load("attack-01")
    store.approve("attack-01", saved.proposal.proposal_id, "Tester")
    assert _postings(database_url) == 1
