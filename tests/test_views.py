import asyncio
import json
from datetime import UTC, datetime

import pytest
from builders import PDF, make_records, make_result
from mcp import Client

from invoice_agent.base import Clause
from invoice_agent.cases import LogEntry, Proposal, SavedCase
from invoice_agent.matching import Difference, Settlement
from invoice_agent.models import ExceptionType
from invoice_agent.result import ToolStep
from invoice_agent.tools import build_server
from invoice_agent.views import Decision, case_row, case_view, log_line, outcome

CLEAN = {"status": "clean", "exception_type": ExceptionType.CLEAN, "reason": ""}
UNREADABLE = {
    "status": "needs_person",
    "exception_type": None,
    "settlement": None,
    "invoice": None,
}
NOON = datetime(2026, 3, 2, 12, tzinfo=UTC)


def _entry(event, reviewer="Ana", **details):
    return LogEntry(at=NOON, event=event, reviewer=reviewer, details=details)


def _saved(case_status="waiting", records=None, log=(), **changes):
    """`records` are those on file now, if they are not the ones of the proposal."""
    proposal = Proposal(
        proposal_id=1,
        method="prompt",
        model="fake",
        created_at=NOON,
        records=make_records(),
        result=make_result(**changes),
    )
    return SavedCase(
        case_id="case-001",
        status=case_status,
        records=records or make_records(),
        pdf=PDF,
        proposal=proposal,
        log=tuple(log),
    )


@pytest.mark.parametrize(
    "kind, title",
    [
        ("clean", "No differences found"),
        ("unit_price", "Unit price differs"),
        ("quantity", "Quantity differs"),
        ("duplicate", "Billed before"),
        ("order_number", "Order number differs"),
        ("tax_total", "Tax or total differs"),
        ("charge", "Charge differs"),
    ],
)
def test_titles(kind, title):
    row = case_row(_saved(exception_type=ExceptionType(kind)).summary)
    assert row.title == title


def test_a_waiting_row():
    row = case_row(_saved().summary)
    assert (row.tab, row.supplier, row.invoice_number) == ("waiting", "Acme", "INV-7")
    assert (row.billed, row.proposed, row.approved) == ("PHP 1,120.00", "PHP 1,008.00", None)
    assert not row.needs_processing and not row.contract_not_checked


def test_an_unreadable_invoice():
    view = case_view(_saved(**UNREADABLE))
    assert view.row.title == "Invoice could not be read"
    assert (view.row.billed, view.row.proposed, view.row.supplier) == (None, None, None)
    assert view.actions == ("reject",)


def test_a_readable_invoice_without_a_known_exception():
    row = case_row(_saved(status="needs_person", exception_type=None, settlement=None).summary)
    assert row.title == "Needs a person"


def test_an_item_billed_twice_does_not_look_clean():
    """Each line matches on its own, so the exception type is still "clean"."""
    kind = ExceptionType.CLEAN
    row = case_row(_saved(status="needs_person", exception_type=kind, settlement=None).summary)
    assert row.title == "Needs a person"
    assert row.tab == "waiting" and row.contract_not_checked


def test_a_clean_case_never_looks_checked():
    view = case_view(_saved(**CLEAN))
    assert view.row.tab == "clean" and view.row.contract_not_checked
    assert view.clause_title is None and view.clauses == ()
    done = case_view(_saved(case_status="posted", **CLEAN))
    assert done.row.tab == "done" and done.row.contract_not_checked


def test_changed_records_move_a_case_to_waiting_without_actions():
    for status, records in [("waiting", make_records(quantity=11)), ("outdated", None)]:
        view = case_view(_saved(case_status=status, records=records, **CLEAN))
        assert view.row.tab == "waiting" and view.row.needs_processing
        assert view.actions == ()


def test_actions():
    assert case_view(_saved()).actions == ("approve", "edit", "reject")
    assert case_view(_saved(status="needs_person", settlement=None)).actions == ("edit", "reject")
    assert case_view(_saved(payable=112_001)).actions == ("edit", "reject")
    assert case_view(_saved(case_status="posted")).actions == ()


def test_a_clause_is_shown_with_its_amendment():
    view = case_view(_saved(clause_id="6.3", amended_by="A2.1"))
    assert view.clause_title == "Clause 6.3, as changed by Amendment 2"
    assert [clause.clause_id for clause in view.clauses] == ["6.3", "A2.1"]


def test_a_contract_without_a_clause_that_applies():
    view = case_view(_saved())
    assert (view.clause_title, view.clauses) == ("No contract clause applies", ())


def test_the_contract_is_the_one_the_proposal_used():
    contract = make_records().contract.model_copy(update={"contract_id": "CTR-02", "clauses": ()})
    now = make_records().model_copy(update={"contract": contract})
    view = case_view(_saved(records=now, clause_id="6.3"))
    assert view.contract.contract_id == "CTR-01" and len(view.clauses) == 1


def test_difference_labels():
    labels = ["unit_price SKU-1", "quantity SKU-1", "charge Fuel surcharge", "total"]
    settlement = Settlement(
        payable=0, differences=tuple(Difference(label=x, billed="1", allowed="0") for x in labels)
    )
    shown = [d.label for d in case_view(_saved(settlement=settlement)).differences]
    assert shown == ["Unit price SKU-1", "Quantity SKU-1", "Fuel surcharge", "Total"]


def test_only_the_name_of_a_charge_is_copied_from_the_invoice():
    # A supplier can give a charge the name of another difference.
    labels = ["unit_price SKU-1", "charge Unit price SKU-1", "total"]
    settlement = Settlement(
        payable=0, differences=tuple(Difference(label=x, billed="1", allowed="0") for x in labels)
    )
    shown = case_view(_saved(settlement=settlement)).differences
    assert [d.label_copied for d in shown] == [False, True, False]


POSTED = _saved("posted", log=[_entry("approved", amount=100_800, reason=""), _entry("posted")])
EDITED = _saved("posted", log=[_entry("edited", amount=90_000, reason="Agreed."), _entry("posted")])
CLOSED = _saved("closed", log=[_entry("approved", amount=0, reason=""), _entry("closed")])
REJECTED = _saved("rejected", log=[_entry("rejected", amount=None, reason="Not ours.")])


def test_a_decided_case_has_an_email():
    email = case_view(POSTED).email
    assert "- Unit price SKU-1: billed PHP 100.00, allowed PHP 90.00\n" in email.body
    assert email.note == ""
    assert "Reason: Agreed." in case_view(EDITED).email.body
    assert case_view(EDITED).email.note
    assert case_view(CLOSED).email.subject == "Invoice INV-7: nothing to pay"
    assert "Reason: Not ours." in case_view(REJECTED).email.body


def test_a_case_without_a_decision_has_no_email():
    assert case_view(_saved()).email is None
    assert case_view(_saved("outdated", log=[_entry("outdated", proposal_id=1)])).email is None


@pytest.mark.parametrize(
    "saved, action, amount, reason",
    [
        (POSTED, "Approved", "PHP 1,008.00", ""),
        (EDITED, "Edited", "PHP 900.00", "Agreed."),
        (CLOSED, "Approved", "PHP 0.00", ""),
        (REJECTED, "Rejected", None, "Not ours."),
    ],
)
def test_decisions(saved, action, amount, reason):
    view = case_view(saved)
    assert view.decision == Decision(action=action, amount=amount, reason=reason, reviewer="Ana")
    assert view.row.approved == amount


def test_a_case_that_waits_has_no_decision():
    assert case_view(_saved(log=[_entry("outdated", proposal_id=1)])).decision is None


def test_an_approved_case_is_done_but_not_posted():
    saved = _saved("approved", log=[_entry("edited", proposal_id=1, amount=5_000, reason="Ok.")])
    view = case_view(saved)
    assert (view.row.tab, view.row.status, view.actions) == ("done", "approved", ())
    expected = "Approved, but not posted yet. Run `invoice-agent resume`."
    assert outcome("approved", saved) == expected


def test_outcomes():
    assert outcome("posted", POSTED) == "case-001: posted PHP 1,008.00"
    assert outcome("closed", CLOSED) == "case-001: closed, nothing was posted"
    assert outcome("rejected", REJECTED) == "case-001: rejected, nothing was posted"
    assert outcome("outdated", _saved("outdated")) == (
        "The records of case-001 changed after the proposal, so nothing was posted. "
        "Run `invoice-agent process case-001` to get a new proposal."
    )


def test_the_log_is_shown_as_text():
    entry = _entry("edited", proposal_id=1, amount=90_000, reason="Agreed.")
    assert log_line(entry).endswith("  edited  proposal 1  PHP 900.00  by Ana  Agreed.")
    assert case_view(_saved(log=[entry])).log == (log_line(entry),)


def _shown_step(name="search_contract", arguments=None, output="[]"):
    asked = {"query": "fuel surcharge"} if arguments is None else arguments
    step = ToolStep(name=name, arguments=asked, output=output)
    (shown,) = case_view(_saved(steps=(step,))).steps
    return shown


def test_a_search_is_shown_as_clauses():
    shown = _shown_step(
        output='{"clause_id":"6.3","text":"Fuel is owed."}\n{"clause_id":"A2.1","text":"In 6.3."}'
    )
    assert (shown.tool, shown.asked, shown.text) == ("search_contract", "fuel surcharge", "")
    assert shown.clauses == (
        Clause(clause_id="6.3", text="Fuel is owed."),
        Clause(clause_id="A2.1", text="In 6.3."),
    )


@pytest.mark.parametrize(
    "output, text",
    [
        ('{"number":"PO-1","lines":[]}', '{"number":"PO-1","lines":[]}'),
        ("Error executing tool get_clause: No clause 99.",) * 2,
        ('{"clause_id":"6.3","text":"Fuel."}\nNot a clause.',) * 2,
        ("[]", "Nothing found."),
    ],
)
def test_other_answers_are_shown_as_text(output, text):
    shown = _shown_step(output=output)
    assert (shown.text, shown.clauses) == (text, ())


def _tool_output(name, **arguments):
    """What the real tool returns, so that a change to it is noticed here."""

    async def ask():
        async with Client(build_server(make_records(quantity=1_200), lambda query: [])) as client:
            return (await client.call_tool(name, arguments)).content

    return "\n".join(block.text for block in asyncio.run(ask()))


def test_an_order_is_shown_in_words():
    shown = _shown_step("get_order", {"number": "PO-1"}, _tool_output("get_order", number="PO-1"))
    assert shown.text == (
        "Order PO-1 from supplier SUP-01, 2026-02-01\nSKU-1 Bolts: 1,200 at PHP 90.00"
    )
    assert shown.clauses == ()


def test_receipts_are_shown_in_words():
    output = _tool_output("get_receipts", order_number="PO-1")
    shown = _shown_step("get_receipts", {"order_number": "PO-1"}, f"{output}\n{output}")
    receipt = "Receipt for order PO-1, 2026-02-15\nSKU-1: 10"
    assert shown.text == f"{receipt}\n{receipt}"


@pytest.mark.parametrize("text", ["<img src=x onerror=alert(1)>", "One.\u2028Two."])
def test_the_text_of_a_clause_is_not_changed(text):
    output = json.dumps({"clause_id": "6.3", "text": text}, ensure_ascii=False)
    assert _shown_step(output=output).clauses == (Clause(clause_id="6.3", text=text),)


@pytest.mark.parametrize(
    "arguments, asked",
    [
        ({"query": 6.3}, "6.3"),
        ({"query": ["a"]}, '["a"]'),
        ({"query": "a", "limit": 2}, "a, 2"),
        ({}, ""),
    ],
)
def test_any_argument_can_be_shown(arguments, asked):
    assert _shown_step(arguments=arguments).asked == asked


def test_a_case_without_steps():
    assert case_view(_saved()).steps == ()
