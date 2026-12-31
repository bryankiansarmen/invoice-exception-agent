import pytest
from builders import make_invoice, make_result

from invoice_agent.emails import draft_email
from invoice_agent.matching import Difference
from invoice_agent.models import ExceptionType

PRICE = Difference(label="Unit price SKU-1", billed="PHP 100.00", allowed="PHP 90.00")
PERMITTED = Difference(label="Freight", billed="PHP 50.00", allowed="PHP 50.00")


def _draft(amount, reason="", as_proposed=True, differences=(PRICE,), **changes):
    return draft_email(make_result(**changes), differences, amount, reason, as_proposed)


def test_a_lower_amount():
    email = _draft(100_800, clause_id="6.3", amended_by="A2.1")
    assert email.subject == "Invoice INV-7: PHP 1,008.00 approved"
    assert email.body == (
        "Hello Acme,\n\n"
        "We checked your invoice INV-7 of 1 March 2026.\n\n"
        "Billed: PHP 1,120.00\n"
        "Approved: PHP 1,008.00\n\n"
        "What we found:\n"
        "- Unit price SKU-1: billed PHP 100.00, allowed PHP 90.00\n\n"
        "Contract: Clause 6.3, as changed by Amendment 2\n\n"
        "If you do not agree, please reply and include any documents that support your invoice.\n\n"
        "Kind regards,\n"
        "Accounts Payable"
    )
    assert email.note == ""
    # The model's reason in the test result.
    assert "None fits." not in email.body


def test_nothing_to_pay():
    email = _draft(0, exception_type=ExceptionType.DUPLICATE)
    assert email.subject == "Invoice INV-7: nothing to pay"
    assert "Approved: PHP 0.00\n" in email.body
    assert "- The same goods were already billed on an earlier invoice.\n" in email.body


def test_a_rejected_invoice():
    email = _draft(None, "Not ours.", as_proposed=False, differences=())
    assert email.subject == "Invoice INV-7: not accepted"
    assert "Billed: PHP 1,120.00\nApproved: nothing, the invoice was not accepted\n" in email.body
    assert "\n\nReason: Not ours.\n\n" in email.body
    assert "What we found" not in email.body and email.note == ""


@pytest.mark.parametrize("amount", [112_000, 112_001])
def test_no_email_if_everything_billed_was_approved(amount):
    assert _draft(amount) is None


@pytest.mark.parametrize("amount", [100_050, None])
def test_a_decision_against_the_proposal_asks_for_a_check(amount):
    assert _draft(amount, "Agreed by phone.", as_proposed=False).note == (
        "What we found comes from the proposal, but you decided otherwise. "
        "Check that it still fits before you send this."
    )


def test_a_difference_that_a_clause_permits_is_left_out():
    changes = {"clause_id": "6.3", "exception_type": ExceptionType.CHARGE}
    email = _draft(None, "Late.", as_proposed=False, differences=(PERMITTED,), **changes)
    for text in ("Freight", "Clause 6.3", "What we found"):
        assert text not in email.body
    assert email.note == ""


@pytest.mark.parametrize(
    "kind, text",
    [
        ("order_number", "- The order number is missing or does not match our order.\n"),
        ("tax_total", "- The tax or total does not match the lines of the invoice.\n"),
    ],
)
def test_problems_that_the_differences_do_not_explain(kind, text):
    assert text in _draft(100_800, exception_type=ExceptionType(kind)).body


def test_tax_that_a_clause_permits_is_not_a_problem():
    changes = {"clause_id": "11.3", "exception_type": ExceptionType.TAX_TOTAL}
    email = _draft(None, "Late.", as_proposed=False, differences=(PERMITTED,), **changes)
    assert "What we found" not in email.body and email.note == ""


def test_no_clause_is_not_mentioned():
    assert "Contract:" not in _draft(100_800).body


def test_an_unreadable_invoice():
    changes = {"invoice": None, "settlement": None, "exception_type": None}
    email = _draft(None, "Blurred.", as_proposed=False, differences=(), **changes)
    assert email.subject == "An invoice that we could not read"
    assert email.body == (
        "Hello,\n\n"
        "We could not read an invoice that you sent, so it was not accepted.\n\n"
        "Reason: Blurred.\n\n"
        "Please send it again as a clear PDF.\n\n"
        "Kind regards,\n"
        "Accounts Payable"
    )
    assert email.note == "The invoice could not be read, so add its number yourself."


def test_line_breaks_in_an_invoice_stay_out_of_the_subject():
    invoice = make_invoice(number="INV-7\nBcc: x")
    assert _draft(0, invoice=invoice).subject == "Invoice INV-7 Bcc: x: nothing to pay"
