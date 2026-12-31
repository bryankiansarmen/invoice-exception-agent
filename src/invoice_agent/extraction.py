"""Read an invoice PDF with the model, and check the result against the text of the PDF."""

import re
from collections import Counter
from datetime import date
from io import BytesIO

from pydantic import ValidationError
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from invoice_agent.base import Record
from invoice_agent.llm import Message, Model, Reply, Request
from invoice_agent.models import CaseRecords, Charge, Invoice, InvoiceLine
from invoice_agent.money import format_php, parse_php

_SYSTEM = """\
Copy this supplier invoice into the fields. Copy every value as it is printed, even if it looks
wrong.
Do not calculate, correct or fill in anything. If the invoice shows no order number, use null.
A charge is an amount listed between the item lines and the subtotal, such as freight.
"""
_NOTHING = {"", "-", "n/a", "none", "null"}
_AMOUNT = re.compile(r"PHP [\d,]+\.\d{2}")
_ORDER_NUMBER = re.compile(r"\bPO-\d+\b")


class ExtractionError(Exception):
    """The invoice could not be read reliably. The message is written for the user."""

    def __init__(self, message: str, reply: Reply | None = None):
        super().__init__(message)
        self.reply = reply


class _PrintedLine(Record):
    sku: str
    description: str
    quantity: int
    unit_price: str
    amount: str


class _PrintedCharge(Record):
    description: str
    amount: str


class _Printed(Record):
    """The invoice as the model copies it. Amounts stay text, so that code converts them."""

    number: str
    supplier_name: str
    order_number: str | None
    issue_date: date
    lines: tuple[_PrintedLine, ...]
    charges: tuple[_PrintedCharge, ...]
    subtotal: str
    tax: str
    total: str


def extract_invoice(pdf: bytes, records: CaseRecords, model: Model) -> tuple[Invoice, Reply]:
    text = _text(pdf)
    reply = model.generate(
        Request(
            system=_SYSTEM,
            messages=(Message(role="user", text="Copy this invoice.", pdf=pdf),),
            output_schema=_Printed.model_json_schema(),
        )
    )
    try:
        invoice = _to_invoice(_Printed.model_validate_json(reply.message.text), records)
        _check_against_text(invoice, text)
    except ValidationError as error:
        raise ExtractionError(
            "The invoice could not be copied into the expected fields.", reply
        ) from error
    except ValueError as error:
        raise ExtractionError(f"The invoice was not read reliably: {error}.", reply) from error
    return invoice, reply


def _text(pdf: bytes) -> str:
    try:
        pages = [page.extract_text() for page in PdfReader(BytesIO(pdf)).pages]
    except PyPdfError as error:
        raise ExtractionError("The PDF could not be opened.") from error
    text = _collapse(" ".join(pages))
    if not text:
        raise ExtractionError("The PDF has no readable text to check against.")
    return text


def _to_invoice(printed: _Printed, records: CaseRecords) -> Invoice:
    order_number = (printed.order_number or "").strip()
    return Invoice(
        number=printed.number.strip(),
        supplier_id=_supplier_id(printed.supplier_name, records),
        supplier_name=_collapse(printed.supplier_name),
        order_number=None if order_number.casefold() in _NOTHING else order_number,
        issue_date=printed.issue_date,
        lines=tuple(
            InvoiceLine(
                sku=line.sku.strip(),
                description=_collapse(line.description),
                quantity=line.quantity,
                unit_price=parse_php(line.unit_price),
                amount=parse_php(line.amount),
            )
            for line in printed.lines
        ),
        charges=tuple(
            Charge(description=_collapse(c.description), amount=parse_php(c.amount))
            for c in printed.charges
        ),
        subtotal=parse_php(printed.subtotal),
        tax=parse_php(printed.tax),
        total=parse_php(printed.total),
    )


def _supplier_id(name: str, records: CaseRecords) -> str:
    """The invoice does not show the supplier's ID, so it comes from their earlier invoices."""
    wanted = _collapse(name).casefold()
    for earlier in records.prior_invoices:
        if earlier.supplier_name.casefold() == wanted:
            return earlier.supplier_id
    raise ValueError(f"no supplier on file is called {name!r}")


def _check_against_text(invoice: Invoice, text: str) -> None:
    if not invoice.lines:
        raise ValueError("it has no item lines")
    copied = [invoice.number]
    copied += [invoice.order_number] if invoice.order_number else []
    for line in invoice.lines:
        copied += [line.sku, f"{line.quantity:,}"]
    copied += [charge.description for charge in invoice.charges]
    for value in copied:
        if not re.search(rf"(?<![\w,.-]){re.escape(value)}(?![\w-]|[,.]\d)", text):
            raise ValueError(f"{value!r} is not printed on it")

    # A value can also be printed in a note that tells the model what to copy.
    for line in invoice.lines:
        if line.quantity * line.unit_price != line.amount:
            raise ValueError(f"the quantity and price of {line.sku} do not give its amount")
    if set(_ORDER_NUMBER.findall(text)) != ({invoice.order_number} - {None}):
        raise ValueError("its order number is not clear")

    if not _has_date(invoice.issue_date, text):
        raise ValueError(f"the date {invoice.issue_date} is not printed on it")

    # Comparing all the amounts also catches a line or charge that was left out or read twice.
    amounts = [invoice.subtotal, invoice.tax, invoice.total]
    amounts += [amount for line in invoice.lines for amount in (line.unit_price, line.amount)]
    amounts += [charge.amount for charge in invoice.charges]
    if Counter(map(format_php, amounts)) != Counter(_AMOUNT.findall(text)):
        raise ValueError("its amounts are not the ones printed on it")


def _has_date(day: date, text: str) -> bool:
    """Whether the date is printed with the month in letters, or as YYYY-MM-DD.

    A form such as 04/10/2026 does not count, because it could mean two dates.
    """
    month = rf"(?:{day:%B}|{day:%b})"
    number = rf"0?{day.day}"
    forms = rf"{number} {month} {day.year}|{month} {number}, {day.year}|{day.isoformat()}"
    return bool(re.search(rf"(?<![\w-])(?:{forms})(?![\w-])", text))


def _collapse(text: str) -> str:
    return " ".join(text.split())
