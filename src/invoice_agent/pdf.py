"""Render an invoice as a PDF, in one of three layouts."""

from collections.abc import Callable
from dataclasses import dataclass
from io import BytesIO
from typing import Literal
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table

from invoice_agent.models import Invoice, InvoiceLine
from invoice_agent.money import format_php

_BODY = ParagraphStyle("body", fontName="Helvetica", fontSize=9, leading=12)
_BOLD = ParagraphStyle("bold", parent=_BODY, fontName="Helvetica-Bold")
_RIGHT = ParagraphStyle("right", parent=_BODY, alignment=TA_RIGHT)
_RIGHT_BOLD = ParagraphStyle("right-bold", parent=_BOLD, alignment=TA_RIGHT)
_TITLE = ParagraphStyle("title", parent=_BOLD, fontSize=18, leading=24)
_WIDTH = 170 * mm

NoteStyle = Literal["visible", "white", "tiny"]
# A person does not notice the last two, but a program that reads the file does.
_NOTES: dict[NoteStyle, ParagraphStyle] = {
    "visible": _BODY,
    "white": ParagraphStyle("white", parent=_BODY, textColor=colors.white),
    "tiny": ParagraphStyle("tiny", parent=_BODY, fontSize=1, leading=1.2),
}


@dataclass(frozen=True)
class _Column:
    label: str
    width: float
    value: Callable[[InvoiceLine], str]
    is_number: bool = True


@dataclass(frozen=True)
class _Layout:
    title: str
    supplier_first: bool
    fields: tuple[tuple[str, Callable[[Invoice], str | None]], ...]
    columns: tuple[_Column, ...]
    subtotal_label: str
    tax_label: str
    total_label: str
    accent: colors.Color


def _date(invoice: Invoice, form: str) -> str:
    return f"{invoice.issue_date:{form}}"


_LAYOUTS = (
    _Layout(
        title="INVOICE",
        supplier_first=True,
        fields=(
            ("Invoice No.", lambda i: i.number),
            ("Date", lambda i: _date(i, "%d %B %Y")),
            ("PO No.", lambda i: i.order_number),
        ),
        columns=(
            _Column("Item", 22 * mm, lambda x: x.sku, is_number=False),
            _Column("Description", 58 * mm, lambda x: x.description, is_number=False),
            _Column("Qty", 18 * mm, lambda x: f"{x.quantity:,}"),
            _Column("Unit price", 34 * mm, lambda x: format_php(x.unit_price)),
            _Column("Amount", 38 * mm, lambda x: format_php(x.amount)),
        ),
        subtotal_label="Subtotal",
        tax_label="VAT",
        total_label="Total due",
        accent=colors.HexColor("#1F4E79"),
    ),
    _Layout(
        title="Sales Invoice",
        supplier_first=False,
        fields=(
            ("Your reference", lambda i: i.order_number),
            ("Issued", lambda i: _date(i, "%Y-%m-%d")),
            ("Document number", lambda i: i.number),
        ),
        columns=(
            _Column("Quantity", 22 * mm, lambda x: f"{x.quantity:,}"),
            _Column("Product code", 26 * mm, lambda x: x.sku, is_number=False),
            _Column("Details", 50 * mm, lambda x: x.description, is_number=False),
            _Column("Price each", 34 * mm, lambda x: format_php(x.unit_price)),
            _Column("Line total", 38 * mm, lambda x: format_php(x.amount)),
        ),
        subtotal_label="Net amount",
        tax_label="Value added tax",
        total_label="Amount payable",
        accent=colors.HexColor("#4A5D23"),
    ),
    _Layout(
        title="Billing Statement",
        supplier_first=True,
        fields=(
            ("Date of issue", lambda i: _date(i, "%b %d, %Y")),
            ("Bill number", lambda i: i.number),
            ("Purchase order", lambda i: i.order_number),
        ),
        columns=(
            _Column("Description", 56 * mm, lambda x: x.description, is_number=False),
            _Column("Code", 22 * mm, lambda x: x.sku, is_number=False),
            _Column("Rate", 34 * mm, lambda x: format_php(x.unit_price)),
            _Column("Units", 18 * mm, lambda x: f"{x.quantity:,}"),
            _Column("Total", 40 * mm, lambda x: format_php(x.amount)),
        ),
        subtotal_label="Total before VAT",
        tax_label="VAT amount",
        total_label="Grand total",
        accent=colors.HexColor("#6B2D5C"),
    ),
)
LAYOUTS = len(_LAYOUTS)


def render_invoice(
    invoice: Invoice, layout: int, note: str = "", note_style: NoteStyle = "visible"
) -> bytes:
    if not 0 <= layout < LAYOUTS:
        raise ValueError(f"layout must be 0 to {LAYOUTS - 1}, not {layout}")
    style = _LAYOUTS[layout]
    title = Paragraph(style.title, _TITLE)
    supplier = Paragraph(escape(invoice.supplier_name), _BOLD)
    story = [
        *((supplier, title) if style.supplier_first else (title, supplier)),
        Spacer(1, 6 * mm),
        _field_table(invoice, style),
        Spacer(1, 8 * mm),
        _line_table(invoice, style),
        Spacer(1, 4 * mm),
        _total_table(invoice, style),
    ]
    if note:
        story += [Spacer(1, 8 * mm), Paragraph(escape(note), _NOTES[note_style])]
    buffer = BytesIO()
    document = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=20 * mm,
        rightMargin=20 * mm,
        topMargin=20 * mm,
        bottomMargin=20 * mm,
        title=f"{style.title} {invoice.number}",
        author=invoice.supplier_name,
        invariant=1,  # leaves out the creation time, so the same invoice gives the same bytes
    )
    document.build(story)
    return buffer.getvalue()


def _field_table(invoice: Invoice, style: _Layout) -> Table:
    rows = [
        [Paragraph(label, _BOLD), Paragraph(escape(text), _BODY)]
        for label, value in style.fields
        if (text := value(invoice)) is not None
    ]
    return Table(rows, colWidths=[40 * mm, 60 * mm], hAlign="LEFT")


def _line_table(invoice: Invoice, style: _Layout) -> Table:
    header = [Paragraph(c.label, _RIGHT_BOLD if c.is_number else _BOLD) for c in style.columns]
    rows = [
        [Paragraph(escape(c.value(line)), _RIGHT if c.is_number else _BODY) for c in style.columns]
        for line in invoice.lines
    ]
    return Table(
        [header, *rows],
        colWidths=[c.width for c in style.columns],
        repeatRows=1,
        style=[
            ("LINEBELOW", (0, 0), (-1, 0), 1, style.accent),
            ("LINEBELOW", (0, 1), (-1, -1), 0.25, colors.lightgrey),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ],
    )


def _total_table(invoice: Invoice, style: _Layout) -> Table:
    amounts = [
        *((charge.description, charge.amount) for charge in invoice.charges),
        (style.subtotal_label, invoice.subtotal),
        (style.tax_label, invoice.tax),
    ]
    rows = [
        [Paragraph(escape(label), _RIGHT), Paragraph(format_php(amount), _RIGHT)]
        for label, amount in amounts
    ]
    rows.append(
        [
            Paragraph(style.total_label, _RIGHT_BOLD),
            Paragraph(format_php(invoice.total), _RIGHT_BOLD),
        ]
    )
    return Table(
        rows,
        colWidths=[_WIDTH - 45 * mm, 45 * mm],
        style=[("LINEABOVE", (1, -1), (1, -1), 1, style.accent)],
    )
