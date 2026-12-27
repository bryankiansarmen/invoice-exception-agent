import time

import pytest
from fakes import FakeModel, call, printed, says, word_search

from invoice_agent.baseline import predict
from invoice_agent.comparison import Outcome, compare, from_rules, measure, to_markdown
from invoice_agent.generator import generate
from invoice_agent.models import ExceptionType
from invoice_agent.pdf import render_invoice
from invoice_agent.scoring import Rate, score
from invoice_agent.search_scoring import is_long

PAIRS = generate(7)
DEV = [(c, a) for c, a in PAIRS if a.split == "dev"]
ANSWERS = [a for _, a in DEV]
WITH_CLAUSE = [a for a in ANSWERS if a.clause_id]
CLEAN = next(a for a in ANSWERS if a.exception_type is ExceptionType.CLEAN)
NO_CLAUSE = call("submit_finding", clause_id=None, reason="None fits.")


def _right(answer, method="agent", **changes):
    values = {
        "case_id": answer.case_id,
        "method": method,
        "exception_type": answer.exception_type,
        "payable": answer.payable,
        "clause_id": answer.clause_id,
    }
    return Outcome(**values | changes)


def _compare(answers, outcomes, long=()):
    (result,) = compare(answers, outcomes, set(long))
    return result


def _mismatch():
    return next((c, a) for c, a in DEV if a.variant == "no_clause")


def _measure(case, method, search, *replies):
    pdf = render_invoice(case.invoice, case.layout)
    model = FakeModel([says(printed(case.invoice)), *replies])
    return measure(case.case_id, method, case.records, pdf, model, search)


@pytest.mark.parametrize("split", ["dev", "held_back"])
def test_the_rules_score_the_same_as_the_baseline(split):
    predictions = {c.case_id: predict(c) for c, _ in PAIRS}
    answers = [a for _, a in PAIRS]
    baseline = score(answers, list(predictions.values()))[split]
    wanted = [a for a in answers if a.split == split]
    result = _compare(wanted, [from_rules(predictions[a.case_id]) for a in wanted])
    assert result.method == "rules"
    for name in ("amount", "contract_amount", "exception_type", "false_alarms"):
        assert getattr(result, name) == getattr(baseline, name)


def test_a_case_sent_to_a_person_is_neither_right_nor_wrong():
    first, second, third = WITH_CLAUSE[:3]
    result = _compare(
        [first, second, third],
        [
            _right(first),
            _right(second, payable=second.payable + 1),
            _right(third, payable=None),
        ],
    )
    assert result.amount == Rate(correct=1, total=3)
    assert (result.wrong_amount, result.sent_to_person) == (1, 1)


@pytest.mark.parametrize("read_as", [ExceptionType.CLEAN, None])
def test_a_clean_invoice_sent_to_a_person_is_a_false_alarm(read_as):
    result = _compare([CLEAN], [_right(CLEAN, exception_type=read_as, payable=None)])
    assert result.false_alarms == Rate(correct=1, total=1)


def test_a_clean_invoice_that_is_paid_is_not_a_false_alarm():
    assert _compare([CLEAN], [_right(CLEAN)]).false_alarms == Rate(correct=0, total=1)


def test_a_right_amount_does_not_hide_a_wrong_clause():
    answer = WITH_CLAUSE[0]
    result = _compare([answer], [_right(answer, clause_id="99.9")])
    assert result.amount.correct == 1
    assert result.clause_cited == Rate(correct=0, total=1)


def test_cases_without_a_clause_do_not_count_as_cited():
    _, without = _mismatch()
    answers = [WITH_CLAUSE[0], without]
    result = _compare(answers, [_right(a) for a in answers])
    assert result.clause_cited == Rate(correct=1, total=1)
    assert result.clause_found == Rate(correct=0, total=1)


def test_a_clause_counts_as_found_if_any_search_returned_it():
    first, second = WITH_CLAUSE[:2]
    outcomes = [
        _right(first, searched=("99.1", "99.2", first.clause_id)),
        _right(second, searched=("99.1",)),
    ]
    assert _compare([first, second], outcomes).clause_found == Rate(correct=1, total=2)


def test_methods_that_do_not_cite_or_search_have_no_rate():
    answer = WITH_CLAUSE[0]
    rules, prompt = compare([answer], [_right(answer, "rules"), _right(answer, "prompt")], set())
    assert (rules.clause_cited, rules.clause_found) == (None, None)
    assert (prompt.clause_cited, prompt.clause_found) == (Rate(correct=1, total=1), None)


def test_long_contracts_and_usage_are_counted_apart():
    first, second = WITH_CLAUSE[:2]
    usage = {"model_calls": 4, "output_tokens": 10, "seconds": 2.0}
    outcomes = [
        _right(first, input_tokens=100, **usage),
        _right(second, input_tokens=400, payable=1, **usage),
        # Clean invoices never reach the contract, so they are only in the overall mean.
        _right(CLEAN, input_tokens=10),
    ]
    result = _compare([first, second, CLEAN], outcomes, {second.case_id, CLEAN.case_id})
    assert result.ordinary_contract_amount == Rate(correct=1, total=1)
    assert result.long_contract_amount == Rate(correct=0, total=1)
    assert (result.ordinary_input_tokens, result.long_input_tokens) == (100, 400)
    assert result.usage.input_tokens == 170
    assert result.usage.model_calls == pytest.approx(8 / 3)
    assert result.usage.seconds == pytest.approx(4 / 3)


@pytest.mark.parametrize("copies", [0, 2])
def test_every_method_must_cover_every_case(copies):
    first, second = WITH_CLAUSE[:2]
    outcomes = [_right(a, m) for a in (first, second) for m in ("rules", "agent")]
    outcomes = [o for o in outcomes if (o.case_id, o.method) != (second.case_id, "agent")]
    outcomes += [_right(second, "agent")] * copies
    with pytest.raises(ValueError, match=f"{second.case_id}.*agent"):
        compare([first, second], outcomes, set())


def test_measure_records_what_the_agent_searched():
    case, answer = _mismatch()
    find = word_search(case.records)

    def slow(query):
        time.sleep(0.05)
        return find(query)

    search = call("search_contract", query="price")
    outcome = _measure(case, "agent", slow, search, search, NO_CLAUSE)
    assert outcome.searched == tuple(c.clause_id for c in find("price")) * 2
    assert len(find("price")) == 2
    assert (outcome.payable, outcome.exception_type) == (answer.payable, answer.exception_type)
    assert (outcome.model_calls, outcome.input_tokens, outcome.output_tokens) == (4, 400, 40)
    assert 0.1 <= outcome.seconds < 1


def test_measure_gives_one_prompt_no_search():
    def search(query):
        raise AssertionError("One prompt must not search.")

    case, answer = _mismatch()
    outcome = _measure(case, "prompt", search, call("search_contract", query="price"), NO_CLAUSE)
    assert (outcome.method, outcome.payable, outcome.searched) == ("prompt", answer.payable, ())


def test_measure_has_no_amount_for_a_person():
    case, _ = _mismatch()
    bad = call("submit_finding", clause_id="99.9", reason="x")
    outcome = _measure(case, "agent", word_search(case.records), *[bad] * 8)
    assert outcome.payable is None


def test_the_table_shows_counts_beside_percentages():
    long = {c.case_id for c, _ in DEV if is_long(c.contract)}
    outcomes = [_right(a, m) for a in ANSWERS for m in ("rules", "prompt", "agent")]
    table = to_markdown(compare(ANSWERS, outcomes, long), "dev", 7, "gemini-test")
    assert "31/31 (100.0%)" in table and "n/a" in table
    assert "seed 7" in table and "gemini-test" in table
    assert table.count("| Agent with search |") == 3
    assert "prompts were written with these cases" in table


def test_the_held_back_table_does_not_warn_about_development_cases():
    answers = [a for _, a in PAIRS if a.split == "held_back"]
    table = to_markdown(compare(answers, [_right(a) for a in answers], set()), "held_back", 7, "m")
    assert "prompts were written with these cases" not in table
