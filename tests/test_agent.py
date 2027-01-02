import asyncio
import json
import logging
from datetime import timedelta

import pytest
from fakes import FakeModel, call, calls, right_submission, says, word_search

from invoice_agent.agent import MAX_MODEL_CALLS, investigate
from invoice_agent.base import Clause
from invoice_agent.generator import generate
from invoice_agent.matching import match_invoice, settle
from invoice_agent.models import ExceptionType
from invoice_agent.money import format_php
from invoice_agent.search import SearchError

CASES = [(c, a) for c, a in generate(7) if a.split == "dev"]
CASE, ANSWER = next(
    (c, a)
    for c, a in CASES
    if a.amended_by and a.variant == "over_cap" and a.exception_type is ExceptionType.CHARGE
)


def _investigate(replies, case=CASE, search=None):
    fake = FakeModel(replies)
    match = match_invoice(case.invoice, case.records)
    return asyncio.run(
        investigate(case.invoice, case.records, match, fake, search or word_search(case.records))
    ), fake


def _right(answer=ANSWER, case=CASE, **changes):
    return right_submission(case, answer, **changes)


def _amendments(clause_id, effective="2026-01-01"):
    return {"amendments": [{"amendment_id": clause_id, "effective": effective}]}


def _last_messages(fake, count=1):
    return fake.requests[-1].messages[-count:]


def test_search_read_and_submit():
    result, fake = _investigate(
        [
            call("search_contract", query="fuel surcharge"),
            call("get_clause", clause_id=ANSWER.clause_id),
            _right(),
        ]
    )
    assert result.problem is None
    assert result.finding.settlement.payable == ANSWER.payable
    assert result.finding.clause_id == ANSWER.clause_id
    assert result.finding.amended_by == ANSWER.amended_by
    assert result.finding.reason == "This clause covers it."
    assert len(result.replies) == 3
    (shown,) = _last_messages(fake)
    clause = next(c for c in CASE.contract.clauses if c.clause_id == ANSWER.clause_id)
    assert json.loads(shown.text) == clause.model_dump()


def test_the_right_submission_settles_every_development_case():
    for case, answer in CASES:
        if answer.clause_id:
            result, _ = _investigate([_right(answer, case)], case)
            assert result.problem is None, (case.case_id, result.problem)
            assert result.finding.settlement.payable == answer.payable


def test_the_model_sees_the_case_but_not_the_amount():
    _, fake = _investigate([_right()])
    (request,) = fake.requests
    (message,) = request.messages
    shown = json.loads(message.text)
    assert shown["exception_type"] == "charge"
    assert shown["invoice"]["total"] == format_php(CASE.invoice.total)
    assert shown["order"]["number"] == CASE.invoice.order_number
    assert shown["received"]
    assert format_php(ANSWER.payable) not in message.text
    assert request.thinking == "medium"
    assert {t.name for t in request.tools} == {
        "get_order",
        "get_receipts",
        "search_contract",
        "get_clause",
        "submit_finding",
    }


def test_no_clause_uses_the_order():
    result, _ = _investigate([call("submit_finding", clause_id=None, reason="None fits.")])
    match = match_invoice(CASE.invoice, CASE.records)
    assert result.finding.settlement == settle(CASE.invoice, match)
    assert (result.finding.clause_id, result.finding.amended_by) == (None, None)


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"clause_id": "99.9"}, "clause 99.9, which does not exist"),
        (_amendments("A9.9"), "clause A9.9, which does not exist"),
        (_amendments(ANSWER.amended_by, "2031-01-01"), "does not state 1 January 2031"),
        ({"limit": "PHP 1.23"}, "does not state PHP 1.23"),
        ({"end": "2031-01-01"}, "does not state 1 January 2031"),
        ({"charge": "Insurance"}, "does not state Insurance"),
    ],
)
def test_a_claim_without_evidence_goes_to_a_person(changes, expected):
    result, _ = _investigate([_right(**changes)])
    assert result.finding is None and expected in result.problem


@pytest.mark.parametrize("written", ["id {}", "clause {}", "Clause id {}", " {} "])
def test_a_clause_number_can_have_a_label(written):
    changes = {"clause_id": written.format(ANSWER.clause_id)}
    changes |= {
        "amendments": [
            {"amendment_id": written.format(a.clause_id), "effective": a.effective.isoformat()}
            for a in ANSWER.amendments
            if a.target == ANSWER.clause_id
        ]
    }
    result, _ = _investigate([_right(**changes)])
    assert result.problem is None
    assert result.finding.clause_id == ANSWER.clause_id
    assert result.finding.amended_by == ANSWER.amended_by
    assert result.finding.settlement.payable == ANSWER.payable


def test_an_amendment_of_another_clause_goes_to_a_person():
    other = next(a for a in ANSWER.amendments if a.target != ANSWER.clause_id)
    result, _ = _investigate([_right(**_amendments(other.clause_id))])
    assert f"{other.clause_id}, which does not change" in result.problem


def test_an_amendment_that_was_cited_but_not_applied_goes_to_a_person():
    written = next(t for t in ANSWER.terms if t.clause_id == ANSWER.clause_id)
    result, _ = _investigate([_right(limit=format_php(written.cap))])
    assert "not applied" in result.problem


@pytest.mark.parametrize(
    ("stated", "accepted"), [("8 percent", True), ("8%", True), ("18%", False), ("8.5%", False)]
)
def test_a_percentage_is_compared_as_a_whole(stated, accepted):
    case, _ = next((c, a) for c, a in CASES if a.exception_type is ExceptionType.UNIT_PRICE)
    text = f"Prices may rise by {stated} from 1 January 2020 through December 31, 2030."
    contract = case.contract.model_copy(update={"clauses": (Clause(clause_id="5.4", text=text),)})
    submission = call(
        "submit_finding",
        clause_id="5.4",
        kind="price_increase",
        start="2020-01-01",
        end="2030-12-31",
        limit="8%",
        reason="Allowed.",
    )
    result, _ = _investigate([submission], case.model_copy(update={"contract": contract}))
    assert (result.finding is not None) is accepted


@pytest.mark.parametrize(
    ("mistake", "expected"),
    [
        (call("delete_order", number="PO-1"), "no tool called delete_order"),
        (call("get_clause", clause_id="99.9"), "No clause 99.9"),
        (call("get_clause"), "clause_id"),
        (call("submit_finding", clause_id=None), "reason"),
        (_right(start="soon"), "start"),
        (_right(end=None), "end"),
        (_right(kind=None), "kind"),
        (_right(limit=None), "limit"),
        (_right(limit="8%"), "limit"),
        (_right(charge=None), "charge"),
        (_right(clause_id="A2.1"), "is an amendment"),
        (_right(amendments=[]), ANSWER.amended_by),
        (_right(kind="tax_exempt", limit=None, charge=None), "tax_exempt"),
    ],
)
def test_the_model_can_correct_a_mistake(mistake, expected):
    result, fake = _investigate([mistake, _right()])
    (message,) = _last_messages(fake)
    assert message.role == "tool" and expected in message.text
    assert result.finding.settlement.payable == ANSWER.payable


def test_two_calls_get_two_results_in_order():
    both = calls(("get_clause", {"clause_id": "1.1"}), ("get_clause", {"clause_id": "99.9"}))
    _, fake = _investigate([both, _right()])
    first, second = _last_messages(fake, 2)
    assert (first.answers, second.answers) == both.message.tool_calls
    assert '"1.1"' in first.text and "No clause 99.9" in second.text


def test_a_submission_beside_other_calls_is_the_one_that_counts():
    submission = _right().message.tool_calls[0].arguments
    mixed = calls(("search_contract", {"query": "freight"}), ("submit_finding", submission))
    result, _ = _investigate([mixed])
    assert result.finding.settlement.payable == ANSWER.payable


def test_every_call_is_answered_when_a_mixed_submission_is_wrong():
    mixed = calls(("search_contract", {"query": "freight"}), ("submit_finding", {}))
    _, fake = _investigate([mixed, _right()])
    assert tuple(m.answers for m in _last_messages(fake, 2)) == mixed.message.tool_calls


@pytest.mark.parametrize("text", ["I think it is clause 6.3.", ""])
def test_a_reply_without_a_call_is_asked_for_one(text):
    result, fake = _investigate([says(text), _right()])
    (message,) = _last_messages(fake)
    assert message.role == "user" and "submit_finding" in message.text
    # Gemini refuses a message with nothing in it.
    assert all(m.text or m.tool_calls for m in fake.requests[-1].messages)
    assert result.finding is not None


def test_a_search_that_fails_stops_the_run(caplog):
    # The model must not take a database that is off for a contract without the clause.
    def search(query):
        raise SearchError("The database is off.")

    with pytest.raises(SearchError, match="is off"):
        _investigate([call("search_contract", query="freight"), _right()], search=search)
    # The tool library logs a traceback for an error that it does not expect.
    assert not [r for r in caplog.records if r.exc_info or r.levelno >= logging.WARNING]


def test_the_agent_stops_after_eight_steps():
    result, fake = _investigate([call("search_contract", query="freight")] * 20)
    assert result.finding is None and "8 steps" in result.problem
    assert len(fake.requests) == len(result.replies) == MAX_MODEL_CALLS == 8


def test_an_amendment_that_was_missed_is_pointed_out_in_every_case():
    for case, answer in CASES:
        if answer.amended_by:
            result, fake = _investigate(
                [_right(answer, case, amendments=[]), _right(answer, case)], case
            )
            (message,) = _last_messages(fake)
            assert answer.amended_by in message.text
            assert result.finding.settlement.payable == answer.payable


PRICED = next(c for c, a in CASES if a.exception_type is ExceptionType.UNIT_PRICE)
ISSUED = PRICED.invoice.issue_date
WRITTEN = "Prices may rise by 4% from 1 January 2020 through December 31, 2030."


def _price_finding(amendments, limit="4%", clauses=(), **changes):
    contract = PRICED.contract.model_copy(
        update={"clauses": (Clause(clause_id="5.4", text=WRITTEN), *clauses)}
    )
    submission = {
        "clause_id": "5.4",
        "amendments": [{"amendment_id": i, "effective": d.isoformat()} for i, d in amendments],
        "kind": "price_increase",
        "start": "2020-01-01",
        "end": "2030-12-31",
        "limit": limit,
        "reason": "Allowed.",
    }
    case = PRICED.model_copy(update={"contract": contract})
    replies = [call("submit_finding", **submission | changes)]
    return _investigate(replies + [says("I am stuck.")] * 7, case)


def _raised(clause_id, day, percent="50%"):
    text = f"From {day.day} {day:%B %Y} by invoice date, the limit in clause 5.4 is {percent}."
    return Clause(clause_id=clause_id, text=text)


def test_an_amendment_that_is_not_in_effect_yet_changes_nothing():
    later = ISSUED + timedelta(days=30)
    clauses = (_raised("A1.1", later),)
    result, _ = _price_finding([("A1.1", later)], clauses=clauses)
    assert result.finding.amended_by is None
    result, _ = _price_finding([("A1.1", later)], "50%", clauses)
    assert result.finding is None and "does not state 50%" in result.problem


def test_an_amendment_counts_from_its_first_day():
    result, _ = _price_finding([("A1.1", ISSUED)], "50%", (_raised("A1.1", ISSUED),))
    assert result.finding.amended_by == "A1.1"


def test_two_amendments_in_effect_on_one_clause_go_to_a_person():
    days = [ISSUED - timedelta(days=n) for n in (20, 10)]
    clauses = (_raised("A1.1", days[0]), _raised("A2.1", days[1], "60%"))
    cited = list(zip(("A1.1", "A2.1"), days, strict=True))
    result, _ = _price_finding(cited, "50%", clauses)
    assert result.finding is None and "more than one amendment" in result.problem


def test_the_kind_of_clause_must_fit_the_mismatch():
    result, fake = _price_finding([], None, kind="tax_exempt")
    assert result.finding is None
    assert any("price_increase" in m.text for m in fake.requests[1].messages if m.role == "tool")


@pytest.mark.parametrize(
    ("subject", "accepted"),
    [
        ("No VAT is owed", True),
        ("Prices are fixed", False),
        ("Freight is owed up to PHP 3,500.00 before VAT", False),
    ],
)
def test_an_exemption_must_come_from_a_clause_about_vat(subject, accepted):
    case = next(c for c, a in CASES if a.variant == "wrong_total")
    text = f"{subject} from 1 January 2020 through December 31, 2030."
    contract = case.contract.model_copy(update={"clauses": (Clause(clause_id="5.4", text=text),)})
    submission = call(
        "submit_finding",
        clause_id="5.4",
        kind="tax_exempt",
        start="2020-01-01",
        end="2030-12-31",
        reason="Exempt.",
    )
    result, _ = _investigate([submission], case.model_copy(update={"contract": contract}))
    assert (result.finding is not None) is accepted
    assert accepted or "exemption from VAT" in result.problem


def test_part_of_the_name_of_a_charge_is_sent_back():
    name = CASE.invoice.charges[0].description
    result, fake = _investigate([_right(charge=name.split()[0]), _right()])
    (message,) = _last_messages(fake)
    assert name in message.text
    assert result.finding.settlement.payable == ANSWER.payable


def _read_whole(replies, case=CASE):
    """Like `_investigate`, but the contract is in the prompt and there is no search."""
    fake = FakeModel(replies)
    match = match_invoice(case.invoice, case.records)
    return asyncio.run(investigate(case.invoice, case.records, match, fake, None)), fake


def test_without_a_search_the_whole_contract_is_in_the_prompt():
    _, fake = _read_whole([_right()])
    (request,) = fake.requests
    lines = request.messages[0].text.splitlines()
    assert all(f"{clause.clause_id} {clause.text}" in lines for clause in CASE.contract.clauses)
    assert [t.name for t in request.tools] == ["submit_finding"]


def test_without_a_search_the_right_submission_settles_every_development_case():
    for case, answer in CASES:
        if answer.clause_id:
            result, _ = _read_whole([_right(answer, case)], case)
            assert result.problem is None, (case.case_id, result.problem)
            assert result.finding.settlement.payable == answer.payable


def test_without_a_search_a_mistake_can_be_corrected():
    result, _ = _read_whole([_right(amendments=[]), _right()])
    assert result.finding.settlement.payable == ANSWER.payable
    assert len(result.replies) == 2


def test_without_a_search_other_tools_do_not_exist():
    _, fake = _read_whole([call("search_contract", query="freight"), _right()])
    (message,) = _last_messages(fake)
    assert message.text == "There is no tool called search_contract."


def test_each_tool_call_is_recorded():
    result, fake = _investigate(
        [
            call("search_contract", query="fuel surcharge"),
            call("get_clause", clause_id="99"),
            _right(),
        ]
    )
    assert [step.name for step in result.steps] == ["search_contract", "get_clause"]
    assert [step.arguments for step in result.steps] == [
        {"query": "fuel surcharge"},
        {"clause_id": "99"},
    ]
    shown = [m.text for m in fake.requests[-1].messages if m.role == "tool"]
    assert [step.output for step in result.steps] == shown
    assert "No clause 99" in result.steps[1].output


def test_only_calls_that_reached_a_tool_are_recorded():
    result, _ = _investigate(
        [
            call("delete_order", number="PO-1"),
            _right(kind=None),
            calls(
                ("get_clause", {"clause_id": ANSWER.clause_id}),
                ("submit_finding", {"clause_id": None, "reason": "None fits."}),
            ),
        ]
    )
    assert result.finding is not None
    assert result.steps == ()


def test_the_model_cannot_post_a_payment():
    _, fake = _investigate([call("search_contract", query="fuel surcharge"), _right()])
    _, read_whole = _read_whole([_right()])
    for request in fake.requests + read_whole.requests:
        assert "post_payment" not in request.model_dump_json()
    _, fake = _investigate([call("post_payment", case_id=CASE.case_id, proposal_id=1), _right()])
    (message,) = _last_messages(fake)
    assert message.text == "There is no tool called post_payment."
