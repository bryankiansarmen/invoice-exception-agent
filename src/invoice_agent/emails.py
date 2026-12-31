"""The draft email to the supplier. Code fills it in, and nothing here sends it."""

from datetime import date

from invoice_agent.base import Record
from invoice_agent.matching import Difference
from invoice_agent.models import ExceptionType, Invoice
from invoice_agent.money import format_php
from invoice_agent.result import Result, clause_title

# Problems that the differences do not explain.
_FINDINGS = {
    ExceptionType.DUPLICATE: "The same goods were already billed on an earlier invoice.",
    ExceptionType.ORDER_NUMBER: "The order number is missing or does not match our order.",
    ExceptionType.TAX_TOTAL: "The tax or total does not match the lines of the invoice.",
}
_REPLY = "If you do not agree, please reply and include any documents that support your invoice."
_SIGNATURE = "Kind regards,\nAccounts Payable"


class Email(Record):
    subject: str
    body: str
    # For the reviewer only. Empty if there is nothing to check.
    note: str


def draft_email(
    result: Result,
    differences: tuple[Difference, ...],
    amount: int | None,
    reason: str,
    as_proposed: bool,
) -> Email | None:
    """Draft an email if less than the billed total was approved.

    `differences` have readable labels. `amount` is None if the invoice was rejected.
    `reason` is the reviewer's, never the model's.
    """
    invoice = result.invoice
    if invoice is None:
        return _unreadable(reason)
    if amount is not None and amount >= invoice.total:
        return None

    # A clause can permit a difference. Then it is not a problem to report.
    problems = [d for d in differences if d.billed != d.allowed]
    permitted_tax = (
        result.exception_type == ExceptionType.TAX_TOTAL and differences and not problems
    )
    findings = []
    if result.exception_type in _FINDINGS and not permitted_tax:
        findings.append(_FINDINGS[result.exception_type])
    findings += [f"{d.label}: billed {d.billed}, allowed {d.allowed}" for d in problems]
    number = _one_line(invoice.number)
    note = ""
    if findings and not as_proposed:
        note = (
            "What we found comes from the proposal, but you decided otherwise. "
            "Check that it still fits before you send this."
        )
    return Email(
        subject=f"Invoice {number}: {_outcome(amount)}",
        body=_join(
            f"Hello {_one_line(invoice.supplier_name)},",
            f"We checked your invoice {number} of {_day(invoice.issue_date)}.",
            _amounts(invoice, amount),
            "\n".join(["What we found:", *(f"- {x}" for x in findings)]) if findings else "",
            f"Contract: {clause_title(result)}" if problems and result.clause_id else "",
            _reason(reason),
            _REPLY,
            _SIGNATURE,
        ),
        note=note,
    )


def _unreadable(reason: str) -> Email:
    return Email(
        subject="An invoice that we could not read",
        body=_join(
            "Hello,",
            "We could not read an invoice that you sent, so it was not accepted.",
            _reason(reason),
            "Please send it again as a clear PDF.",
            _SIGNATURE,
        ),
        note="The invoice could not be read, so add its number yourself.",
    )


def _outcome(amount: int | None) -> str:
    if amount is None:
        return "not accepted"
    return f"{format_php(amount)} approved" if amount else "nothing to pay"


def _amounts(invoice: Invoice, amount: int | None) -> str:
    approved = "nothing, the invoice was not accepted" if amount is None else format_php(amount)
    return f"Billed: {format_php(invoice.total)}\nApproved: {approved}"


def _reason(reason: str) -> str:
    return f"Reason: {reason}" if reason else ""


def _day(day: date) -> str:
    return f"{day.day} {day:%B %Y}"


def _one_line(text: str) -> str:
    """Text from a PDF can have line breaks, which a subject cannot."""
    return " ".join(text.split())


def _join(*parts: str) -> str:
    return "\n\n".join(part for part in parts if part)
