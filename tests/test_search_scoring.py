import pytest

from invoice_agent.generator import generate
from invoice_agent.models import ExceptionType
from invoice_agent.search_scoring import METHODS, SearchScore, queries, score_search, to_markdown

CASES = [case for case, _ in generate(7)]
ANSWERS = [answer for _, answer in generate(7)]
BY_ID = {answer.case_id: answer for answer in ANSWERS}
CONTRACTS = {case.case_id: case.contract for case in CASES}


def _right_clause(case_id):
    wanted = BY_ID[case_id].clause_id
    return next(c for c in CONTRACTS[case_id].clauses if c.clause_id == wanted)


def _totals(scores):
    return {
        method: (
            sum(s.found for s in scores if s.method == method),
            sum(s.total for s in scores if s.method == method),
        )
        for method in METHODS
    }


def test_a_perfect_search_finds_everything():
    scores = score_search(CASES, ANSWERS, lambda method, case_id, query: [_right_clause(case_id)])
    assert _totals(scores) == dict.fromkeys(METHODS, (93, 93))
    assert all(s.total > 0 for s in scores) and len(scores) == 2 * len(METHODS)


def test_an_empty_search_finds_nothing():
    scores = score_search(CASES, ANSWERS, lambda method, case_id, query: [])
    assert _totals(scores) == dict.fromkeys(METHODS, (0, 93))


def test_long_contracts_are_counted_apart():
    def search(method, case_id, query):
        return [_right_clause(case_id)] if len(CONTRACTS[case_id].clauses) > 100 else []

    for score in score_search(CASES, ANSWERS, search):
        assert score.found == (score.total if score.long else 0)


def test_only_the_first_five_count():
    def search(method, case_id, query):
        right = _right_clause(case_id)
        others = [c for c in CONTRACTS[case_id].clauses if c != right]
        # "words" has the right clause fifth, and every other method has it sixth.
        place = 4 if method == "words" else 5
        return [*others[:place], right]

    totals = _totals(score_search(CASES, ANSWERS, search))
    assert totals.pop("words") == (93, 93)
    assert set(totals.values()) == {(0, 93)}


def test_held_back_cases_are_never_searched():
    searched = set()
    score_search(CASES, ANSWERS, lambda method, case_id, query: searched.add(case_id) or [])
    assert searched == {a.case_id for a in ANSWERS if a.split == "dev" and a.clause_id}


def test_a_missing_case_is_an_error():
    missing = next(a.case_id for a in ANSWERS if a.split == "dev" and a.clause_id)
    cases = [case for case in CASES if case.case_id != missing]
    with pytest.raises(ValueError, match=missing):
        score_search(cases, ANSWERS, lambda *_: [])


def test_charge_queries_name_the_charge():
    case = next(c for c in CASES if BY_ID[c.case_id].exception_type is ExceptionType.CHARGE)
    name = case.invoice.charges[0].description
    assert queries(case, ExceptionType.CHARGE) == (
        name,
        f"is {name} an allowed extra charge",
        f"maximum amount for {name}",
    )


def test_the_table_has_a_row_for_each_method():
    scores = [
        SearchScore(method=method, long=long, found=found, total=40)
        for method in METHODS
        for long, found in ((False, 30), (True, 10))
    ]
    table = to_markdown(scores, seed=7)
    assert table.count("| 30/40 (75.0%) | 10/40 (25.0%) |") == len(METHODS)
    assert "seed 7" in table
