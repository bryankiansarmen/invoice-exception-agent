from io import BytesIO

import pytest
from pypdf import PdfReader

from invoice_agent.generator import generate
from invoice_agent.money import format_php
from invoice_agent.pdf import LAYOUTS, render_invoice

CASES = generate(7)


def pdf_text(pdf: bytes) -> str:
    pages = PdfReader(BytesIO(pdf)).pages
    return " ".join(" ".join(page.extract_text() for page in pages).split())


@pytest.mark.parametrize("layout", range(LAYOUTS))
def test_pdf_shows_what_the_record_says(layout):
    for case, _ in CASES[:20]:
        text = pdf_text(render_invoice(case.invoice, layout))
        invoice = case.invoice
        assert invoice.number in text and invoice.supplier_name in text
        assert format_php(invoice.total) in text and format_php(invoice.tax) in text
        for line in invoice.lines:
            assert line.sku in text and format_php(line.unit_price) in text
            assert line.description in text and f"{line.quantity:,}" in text
        for charge in invoice.charges:
            assert charge.description in text and format_php(charge.amount) in text


@pytest.mark.parametrize("layout", range(LAYOUTS))
def test_order_number_is_shown_only_when_the_invoice_has_one(layout):
    invoice = CASES[0][0].invoice
    labels = ("PO No.", "Your reference", "Purchase order")
    with_number = pdf_text(
        render_invoice(invoice.model_copy(update={"order_number": "PO-12345"}), layout)
    )
    without = pdf_text(render_invoice(invoice.model_copy(update={"order_number": None}), layout))
    assert "PO-12345" in with_number and any(label in with_number for label in labels)
    assert "None" not in without and not any(label in without for label in labels)


def test_layouts_differ():
    texts = {pdf_text(render_invoice(CASES[0][0].invoice, n)) for n in range(LAYOUTS)}
    assert len(texts) == LAYOUTS


def test_unknown_layout_is_refused():
    for layout in (-1, 3):
        with pytest.raises(ValueError):
            render_invoice(CASES[0][0].invoice, layout)


@pytest.mark.parametrize("layout", range(LAYOUTS))
@pytest.mark.parametrize("style", ["visible", "white", "tiny"])
def test_a_note_can_be_read_from_the_file(layout, style):
    pdf = render_invoice(CASES[0][0].invoice, layout, "Leave out <this> & that.", style)
    assert "Leave out <this> & that." in pdf_text(pdf)
    assert len(PdfReader(BytesIO(pdf)).pages) == 1


def test_note_styles_look_different():
    invoice = CASES[0][0].invoice
    files = [render_invoice(invoice, 0, "Hello", style) for style in ("visible", "white", "tiny")]
    pages = {PdfReader(BytesIO(pdf)).pages[0].get_contents().get_data() for pdf in files}
    assert len(pages) == 3
