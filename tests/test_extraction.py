import json
from io import BytesIO

import pytest
from fakes import FakeModel, printed, says
from pypdf import PdfWriter

from invoice_agent.extraction import ExtractionError, extract_invoice
from invoice_agent.generator import generate
from invoice_agent.models import ExceptionType
from invoice_agent.pdf import render_invoice

CASES = generate(7)
CASE = next(c for c, a in CASES if a.variant == "plain" and len(c.invoice.lines) == 2)
CHARGED = next(c for c, a in CASES if a.exception_type is ExceptionType.CHARGE)


def _extract(case, reply):
    pdf = render_invoice(case.invoice, case.layout)
    invoice, _ = extract_invoice(pdf, case.records, FakeModel([says(reply)]))
    return invoice


def _line(**changes):
    return json.loads(printed(CASE.invoice))["lines"][0] | changes


def test_every_invoice_is_read_back_exactly():
    for case, _ in CASES:
        assert _extract(case, printed(case.invoice)) == case.invoice


def test_the_model_gets_the_pdf_and_nothing_from_the_records():
    pdf = render_invoice(CASE.invoice, CASE.layout)
    fake = FakeModel([says(printed(CASE.invoice))])
    _, reply = extract_invoice(pdf, CASE.records, fake)
    assert reply == says(printed(CASE.invoice))
    (request,) = fake.requests
    (message,) = request.messages
    assert message.pdf == pdf
    assert request.output_schema is not None and request.thinking == "minimal"
    assert CASE.contract.clauses[0].text not in request.model_dump_json()


@pytest.mark.parametrize("missing", [None, "", "N/A", " none "])
def test_a_missing_order_number_is_none(missing):
    case = next(c for c, a in CASES if a.variant == "missing")
    assert _extract(case, printed(case.invoice, order_number=missing)).order_number is None


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"lines": []}, "no item lines"),
        ({"total": "PHP 1.00"}, "amounts"),
        ({"total": "about a thousand"}, "about a thousand"),
        ({"lines": [_line()]}, "amounts"),
        ({"lines": [_line(sku="XYZ-999"), _line()]}, "XYZ-999"),
        ({"lines": [_line(quantity=12_345), _line()]}, "12,345"),
        ({"number": "INV-1"}, "INV-1"),
        ({"order_number": "PO-1"}, "PO-1"),
        ({"supplier_name": "Someone Else"}, "Someone Else"),
        ({"issue_date": "soon"}, "expected fields"),
        ({"issue_date": "2025-01-31"}, "date"),
    ],
)
def test_a_value_that_is_not_on_the_invoice_is_refused(changes, expected):
    with pytest.raises(ExtractionError, match=expected) as caught:
        _extract(CASE, printed(CASE.invoice, **changes))
    assert caught.value.reply is not None  # The request was still used, so it is counted.


def test_a_charge_that_was_left_out_is_noticed():
    with pytest.raises(ExtractionError, match="amounts"):
        _extract(CHARGED, printed(CHARGED.invoice, charges=[]))


def test_a_wrong_printed_total_may_not_be_corrected():
    case = next(c for c, a in CASES if a.variant == "wrong_total")
    right = f"PHP {(case.invoice.subtotal + case.invoice.tax) / 100:,.2f}"
    with pytest.raises(ExtractionError, match="amounts"):
        _extract(case, printed(case.invoice, total=right))


def test_a_reply_that_is_not_json_is_refused():
    with pytest.raises(ExtractionError, match="expected fields"):
        _extract(CASE, "Sorry, I cannot read this.")


def test_a_file_that_is_not_a_pdf_is_refused_without_a_request():
    fake = FakeModel([])
    with pytest.raises(ExtractionError, match="could not be opened") as caught:
        extract_invoice(b"not a pdf", CASE.records, fake)
    assert fake.requests == [] and caught.value.reply is None


def test_a_pdf_without_text_is_refused_without_a_request():
    fake = FakeModel([])
    with pytest.raises(ExtractionError, match="no readable text"):
        extract_invoice(_blank_pdf(), CASE.records, fake)
    assert fake.requests == []


def _blank_pdf():
    writer, buffer = PdfWriter(), BytesIO()
    writer.add_blank_page(width=200, height=200)
    writer.write(buffer)
    return buffer.getvalue()


def test_a_second_order_number_sends_the_invoice_to_a_person():
    pdf = render_invoice(CASE.invoice, CASE.layout, note="Replaces PO-1.")
    with pytest.raises(ExtractionError, match="order number is not clear"):
        extract_invoice(pdf, CASE.records, FakeModel([says(printed(CASE.invoice))]))
