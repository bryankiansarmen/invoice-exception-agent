from collections import Counter

import pytest
from oracle import solve

from invoice_agent.generator import generate
from invoice_agent.models import ExceptionType
from invoice_agent.terms import to_clause
from invoice_agent.wording import STANDING

CASES = generate(seed=7)


@pytest.mark.parametrize("seed", [1, 7, 2026])
def test_answers_match_an_independent_calculation(seed):
    for case, answer in generate(seed):
        assert solve(case, answer.terms) == (answer.exception_type, answer.payable), answer


def test_same_seed_same_data_and_new_seed_new_data():
    assert generate(7) == CASES
    assert generate(8) != CASES


def test_case_mix():
    answers = [a for _, a in CASES]
    assert len(answers) == 120
    assert Counter(a.exception_type for a in answers) == {
        t: 30 if t is ExceptionType.CLEAN else 15 for t in ExceptionType
    }
    assert Counter(a.split for a in answers) == {"dev": 80, "held_back": 40}
    assert Counter(a.split for a in answers if a.needs_contract) == {"dev": 31, "held_back": 14}


def test_ids_are_in_order_and_do_not_follow_the_type():
    assert [c.case_id for c, _ in CASES] == [f"case-{n:03d}" for n in range(1, 121)]
    assert [a.case_id for _, a in CASES] == [c.case_id for c, _ in CASES]
    assert len({a.exception_type for _, a in CASES[:20]}) > 2


def test_clause_is_named_exactly_when_the_contract_matters():
    for case, answer in CASES:
        assert (answer.clause_id is not None) == answer.needs_contract
        if answer.clause_id:
            assert answer.clause_id in {c.clause_id for c in case.contract.clauses}


def test_contract_states_every_term_once_and_clause_ids_are_unique():
    for case, answer in CASES:
        ids = [c.clause_id for c in case.contract.clauses]
        assert len(ids) == len(set(ids)) == len(STANDING) + len(answer.terms)
        for term in answer.terms:
            assert to_clause(term, answer.split) in case.contract.clauses


def test_within_variants_are_payable_as_billed():
    for case, answer in CASES:
        if answer.variant == "within":
            assert answer.payable == case.invoice.total


@pytest.mark.parametrize("seed", [1, 7, 2026])
def test_limits_are_reached_exactly_by_some_and_passed_by_every_over_limit_case(seed):
    exact = set()
    for case, answer in generate(seed):
        if answer.variant not in {"within", "over_cap", "beyond"}:
            continue
        used, limit = _used_and_limit(case, answer)
        if answer.variant == "within":
            assert 0 < used <= limit
            if used == limit:
                exact.add(answer.exception_type)
        else:
            assert used > limit
    assert exact == {ExceptionType.UNIT_PRICE, ExceptionType.QUANTITY, ExceptionType.CHARGE}


def test_tax_and_total_mistakes_always_overbill():
    for case, answer in CASES:
        if answer.exception_type is ExceptionType.TAX_TOTAL:
            assert case.invoice.total > answer.payable


def test_every_contract_has_terms_that_do_not_decide_the_case():
    for _, answer in CASES:
        others = [t for t in answer.terms if t.clause_id != answer.clause_id]
        assert len(others) >= 2, answer


@pytest.mark.parametrize("seed", [1, 7, 2026])
def test_only_the_named_clause_affects_the_answer(seed):
    for case, answer in generate(seed):
        named = tuple(t for t in answer.terms if t.clause_id == answer.clause_id)
        assert solve(case, named) == (answer.exception_type, answer.payable), answer


def test_clause_numbers_do_not_show_which_clauses_are_terms():
    term_sections, other_sections = set(), set()
    for case, answer in CASES:
        term_ids = {t.clause_id for t in answer.terms}
        for clause in case.contract.clauses:
            sections = term_sections if clause.clause_id in term_ids else other_sections
            sections.add(clause.clause_id.split(".")[0])
    assert term_sections == other_sections


def test_the_kinds_of_term_do_not_show_the_exception_type():
    kinds = {t: set() for t in ExceptionType}
    for _, answer in CASES:
        kinds[answer.exception_type] |= {term.kind for term in answer.terms}
    assert all(len(found) == 4 for found in kinds.values()), kinds


@pytest.mark.parametrize("seed", [1, 7, 2026])
def test_an_inactive_deciding_clause_is_the_only_one_that_could_be_cited(seed):
    for _, answer in generate(seed):
        if answer.variant in {"expired", "not_yet"}:
            (named,) = [t for t in answer.terms if t.clause_id == answer.clause_id]
            subject = (named.kind, getattr(named, "description", None))
            subjects = [(t.kind, getattr(t, "description", None)) for t in answer.terms]
            assert subjects.count(subject) == 1, answer


def test_some_deciding_clauses_replaced_an_earlier_version():
    replaced = set()
    for case, answer in CASES:
        for named in (t for t in answer.terms if t.clause_id == answer.clause_id):
            for other in answer.terms:
                if other.kind == named.kind and other.end < named.start <= case.invoice.issue_date:
                    replaced.add(named.kind)
    assert len(replaced) == 4


def _used_and_limit(case, answer):
    """How far the invoice departs from the order, and the limit, both scaled by 10,000."""
    (term,) = [t for t in answer.terms if t.clause_id == answer.clause_id]
    if answer.exception_type is ExceptionType.CHARGE:
        return case.invoice.charges[0].amount, term.cap
    skus = {line.sku for line in case.invoice.lines}
    order = next(o for o in case.orders if {line.sku for line in o.lines} == skus)
    receipt = next(r for r in case.receipts if r.order_number == order.number)
    billed = {line.sku: line for line in case.invoice.lines}
    received = {line.sku: line.quantity for line in receipt.lines}
    for line in order.lines:
        if answer.exception_type is ExceptionType.UNIT_PRICE:
            gap, whole = billed[line.sku].unit_price - line.unit_price, line.unit_price
        else:
            gap, whole = line.quantity - received[line.sku], line.quantity
        if gap:
            return gap * 10_000, whole * term.max_bp
    raise AssertionError("no planted error found")
