from collections import Counter

import pytest
from oracle import solve

from invoice_agent.generator import generate
from invoice_agent.models import ExceptionType
from invoice_agent.terms import amend, amendment_clause, to_clause
from invoice_agent.wording import AMENDMENTS, STANDING

CASES = generate(seed=7)


def _long(case):
    return len(case.contract.clauses) > 100


@pytest.mark.parametrize("seed", [1, 7, 2026])
def test_answers_match_an_independent_calculation(seed):
    for case, answer in generate(seed):
        assert solve(case, answer.terms, answer.amendments) == (
            answer.exception_type,
            answer.payable,
        ), answer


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


def test_contract_states_every_term_and_amendment_in_its_own_split():
    for case, answer in CASES:
        for term in answer.terms:
            assert to_clause(term, answer.split) in case.contract.clauses
        for amendment in answer.amendments:
            assert amendment_clause(amendment, answer.split) in case.contract.clauses
        assert set(STANDING) <= {c.text for c in case.contract.clauses}


def test_long_contracts_are_spread_evenly():
    def count(*, split, contract):
        cases = [
            c for c, a in CASES if a.split == split and (a.clause_id is not None or not contract)
        ]
        return sum(map(_long, cases)), len(cases)

    assert count(split="dev", contract=False) == (39, 80)
    assert count(split="held_back", contract=False) == (24, 40)
    assert count(split="dev", contract=True) == (14, 31)
    assert count(split="held_back", contract=True) == (8, 14)


def test_long_contracts_have_170_to_210_clauses_with_no_repeats():
    for case, _ in CASES:
        if _long(case):
            clauses = case.contract.clauses
            assert 170 <= len(clauses) <= 210
            assert len({c.clause_id for c in clauses}) == len(clauses)
            assert len({c.text for c in clauses}) == len(clauses)


def test_product_names_fit_their_sentence():
    texts = {c.text for case, _ in CASES for c in case.contract.clauses}
    freight = "is arranged by the Supplier, who chooses the carrier and books the vehicle."
    assert f"Freight for copy paper A4, ream {freight}" in texts
    assert f"Freight for LED tube lamp, 18 W {freight}" in texts
    assert any(text.startswith("Copy paper A4, ream is stored") for text in texts)


def test_clauses_are_in_number_order():
    for case, _ in CASES:
        ids = [c.clause_id for c in case.contract.clauses]
        assert _long(case) or 40 <= len(ids) == len(set(ids)) <= 60
        amendments = [i for i in ids if i.startswith("A")]
        main = [i for i in ids if not i.startswith("A")]
        assert ids == main + amendments
        assert main == sorted(main, key=lambda i: tuple(map(int, i.split("."))))
        assert amendments == [f"A{n}.1" for n in range(1, len(amendments) + 1)]


def test_amendments_are_numbered_in_the_order_they_take_effect():
    for _, answer in CASES:
        days = [a.effective for a in answer.amendments]
        assert days == sorted(days)


def test_amended_cases_are_in_both_splits():
    amended = [a for _, a in CASES if a.amended_by]
    assert Counter(a.split for a in amended) == {"dev": 14, "held_back": 7}


@pytest.mark.parametrize("seed", [1, 7, 2026])
def test_ignoring_the_deciding_amendment_gives_a_wrong_amount(seed):
    for case, answer in generate(seed):
        if answer.amended_by:
            rest = tuple(a for a in answer.amendments if a.clause_id != answer.amended_by)
            assert solve(case, answer.terms, rest)[1] != answer.payable, answer


@pytest.mark.parametrize("seed", [1, 7, 2026])
def test_the_deciding_amendment_starts_while_its_clause_is_still_open(seed):
    for case, answer in generate(seed):
        if answer.amended_by:
            (amendment,) = [a for a in answer.amendments if a.clause_id == answer.amended_by]
            (first,) = [t for t in answer.terms if t.clause_id == answer.clause_id]
            assert amendment.target == answer.clause_id
            now = amend(first, answer.amendments, case.invoice.issue_date)
            assert amendment.effective <= min(first.end, now.end, case.invoice.issue_date)


@pytest.mark.parametrize("seed", [1, 7, 2026])
def test_other_amendments_do_not_matter(seed):
    for case, answer in generate(seed):
        named = tuple(a for a in answer.amendments if a.clause_id == answer.amended_by)
        assert solve(case, answer.terms, named) == (answer.exception_type, answer.payable)
        others = [a for a in answer.amendments if a not in named]
        assert others and len(answer.amendments) in (2, 3)
        assert {a.target for a in answer.amendments} <= {t.clause_id for t in answer.terms}
        assert answer.clause_id not in {a.target for a in others}


def test_the_number_of_amendments_in_effect_does_not_show_an_amended_case():
    counts = {True: set(), False: set()}
    for seed in range(10):
        for case, answer in generate(seed):
            started = [a for a in answer.amendments if a.effective <= case.invoice.issue_date]
            shape = (len(started), len(answer.amendments))
            counts[answer.amended_by is not None].add(shape)
    assert counts[True] == counts[False]
    assert len(counts[True]) > 2


def test_the_deciding_amendment_looks_like_ones_that_do_not_matter():
    deciding, others = set(), set()
    for seed in range(10):
        for case, answer in generate(seed):
            terms = {t.clause_id: t for t in answer.terms}
            for amendment in answer.amendments:
                if amendment.effective > case.invoice.issue_date:
                    continue
                name, value = amendment.change
                term = terms[amendment.target]
                first = getattr(term, name)
                look = (term.kind, name, value > first, first if name == "max_bp" else None)
                (deciding if amendment.clause_id == answer.amended_by else others).add(look)
    assert deciding <= others, deciding - others
    assert {(name, up) for _, name, up, _ in deciding} == {
        ("start", True),
        ("end", True),
        ("end", False),
        ("max_bp", True),
        ("max_bp", False),
        ("cap", True),
        ("cap", False),
    }


def test_large_first_caps_do_not_show_the_deciding_clause():
    largest = {True: 0, False: 0}
    for seed in range(10):
        for _, answer in generate(seed):
            for term in answer.terms:
                if term.kind == "permitted_charge":
                    decides = term.clause_id == answer.clause_id
                    largest[decides] = max(largest[decides], term.cap)
    assert min(largest.values()) > 900_000


def test_every_kind_of_amendment_is_in_both_splits():
    kinds = {"dev": set(), "held_back": set()}
    for _, answer in CASES:
        kinds[answer.split] |= {a.change[0] for a in answer.amendments}
    assert kinds["dev"] == kinds["held_back"] == set(AMENDMENTS)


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
        assert solve(case, named, answer.amendments) == (answer.exception_type, answer.payable), (
            answer
        )


@pytest.mark.parametrize(("long", "sections"), [(False, 20), (True, 60)])
def test_clause_numbers_do_not_show_which_clauses_are_terms(long, sections):
    thirds = {"terms": Counter(), "others": Counter()}
    for seed in range(3):
        for case, answer in generate(seed):
            if _long(case) is not long:
                continue
            term_ids = {t.clause_id for t in answer.terms}
            for clause in case.contract.clauses:
                if clause.clause_id.startswith("A"):
                    continue
                section = int(clause.clause_id.split(".")[0])
                assert 1 <= section <= sections
                group = "terms" if clause.clause_id in term_ids else "others"
                thirds[group][(section - 1) * 3 // sections] += 1
    for counts in thirds.values():
        assert all(0.25 < counts[n] / counts.total() < 0.42 for n in range(3)), thirds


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
    term = amend(term, answer.amendments, case.invoice.issue_date)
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
