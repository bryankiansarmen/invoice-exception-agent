import asyncio
import json

import pytest
from fakes import FakeModel, call, calls, says

from invoice_agent.agent import MAX_MODEL_CALLS, investigate
from invoice_agent.base import Clause
from invoice_agent.generator import generate
from invoice_agent.matching import match_invoice, settle
from invoice_agent.models import ExceptionType
from invoice_agent.money import format_php
from invoice_agent.terms import amend

CASES = [(c, a) for c, a in generate(7) if a.split == "dev"]
CASE, ANSWER = next(
    (c, a)
    for c, a in CASES
    if a.amended_by and a.variant == "over_cap" and a.exception_type is ExceptionType.CHARGE
)


def _investigate(replies, case=CASE):
    fake = FakeModel(replies)
    match = match_invoice(case.invoice, case.records)
    return asyncio.run(investigate(case.invoice, case.records, match, fake)), fake


def _right(answer=ANSWER, case=CASE, **changes):
    """The submission of a model that makes no mistake, apart from `changes`."""
    written = next(t for t in answer.terms if t.clause_id == answer.clause_id)
    term = amend(written, answer.amendments, case.invoice.issue_date)
    limit = None
    if hasattr(term, "max_bp"):
        limit = f"{term.max_bp / 100:g}%"
    elif hasattr(term, "cap"):
        limit = format_php(term.cap)
    submission = {
        "clause_id": term.clause_id,
        "amendment_id": answer.amended_by,
        "kind": term.kind,
        "start": term.start.isoformat(),
        "end": term.end.isoformat(),
        "limit": limit,
        "charge": getattr(term, "description", None),
        "reason": "This clause covers it.",
    }
    return call("submit_finding", **submission | changes)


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
        ({"amendment_id": "A9.9"}, "clause A9.9, which does not exist"),
        ({"limit": "PHP 1.23"}, "does not state PHP 1.23"),
        ({"end": "2031-01-01"}, "does not state 1 January 2031"),
        ({"charge": "Insurance"}, "does not state Insurance"),
    ],
)
def test_a_claim_without_evidence_goes_to_a_person(changes, expected):
    result, _ = _investigate([_right(**changes)])
    assert result.finding is None and expected in result.problem


def test_an_amendment_of_another_clause_goes_to_a_person():
    other = next(a for a in ANSWER.amendments if a.target != ANSWER.clause_id)
    result, _ = _investigate([_right(amendment_id=other.clause_id)])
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


def test_the_agent_stops_after_eight_steps():
    result, fake = _investigate([call("search_contract", query="freight")] * 20)
    assert result.finding is None and "8 steps" in result.problem
    assert len(fake.requests) == len(result.replies) == MAX_MODEL_CALLS == 8
