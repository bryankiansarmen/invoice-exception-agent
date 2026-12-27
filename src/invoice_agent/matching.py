"""Compare an invoice with the buyer's records, and calculate what is owed."""

from collections import Counter

from invoice_agent.base import Record
from invoice_agent.models import (
    CaseRecords,
    Charge,
    ExceptionType,
    Invoice,
    InvoiceLine,
    OrderLine,
    PurchaseOrder,
)
from invoice_agent.money import VAT_BP, apply_bp, format_php, with_tax
from invoice_agent.terms import (
    PermittedCharge,
    PriceIncrease,
    ShortDelivery,
    TaxExempt,
    Term,
    is_active,
)


class Match(Record):
    exception_type: ExceptionType
    # None if no order, or more than one, could be the one billed.
    order: PurchaseOrder | None
    received: dict[str, int]


class Difference(Record):
    """`allowed` equals `billed` where a clause permits the difference."""

    label: str
    billed: str
    allowed: str


class Settlement(Record):
    payable: int
    differences: tuple[Difference, ...]


def match_invoice(invoice: Invoice, records: CaseRecords) -> Match:
    order = _find_order(invoice, records)
    if order is None:
        return Match(exception_type=ExceptionType.ORDER_NUMBER, order=None, received={})
    received = _received(records, order)
    if any(
        earlier.order_number == order.number and _goods(earlier) == _goods(invoice)
        for earlier in records.prior_invoices
    ):
        exception_type = ExceptionType.DUPLICATE
    else:
        exception_type = _classify(invoice, order, received)
    return Match(exception_type=exception_type, order=order, received=received)


def settle(invoice: Invoice, match: Match, term: Term | None = None) -> Settlement:
    """What is owed under `term`, which must already have its amendments applied."""
    if match.order is None or match.exception_type is ExceptionType.DUPLICATE:
        return Settlement(payable=0, differences=(_total_difference(invoice, 0),))
    if term and not is_active(term, invoice.issue_date):
        term = None

    ordered = {line.sku: line for line in match.order.lines}
    subtotal = 0
    differences = []
    for line in invoice.lines:
        order_line = ordered[line.sku]
        price = _allowed_price(line, order_line, term)
        received = match.received.get(line.sku, 0)
        quantity = _allowed_quantity(line, order_line, received, term)
        subtotal += price * quantity
        if line.unit_price != order_line.unit_price:
            differences.append(
                Difference(
                    label=f"unit_price {line.sku}",
                    billed=format_php(line.unit_price),
                    allowed=format_php(price),
                )
            )
        if line.quantity > received:
            differences.append(
                Difference(
                    label=f"quantity {line.sku}",
                    billed=f"{line.quantity:,}",
                    allowed=f"{quantity:,}",
                )
            )
    for charge in invoice.charges:
        amount = _allowed_charge(charge, term)
        subtotal += amount
        differences.append(
            Difference(
                label=f"charge {charge.description}",
                billed=format_php(charge.amount),
                allowed=format_php(amount),
            )
        )

    payable = subtotal if isinstance(term, TaxExempt) else with_tax(subtotal)
    if not differences and match.exception_type is not ExceptionType.CLEAN:
        differences.append(_total_difference(invoice, payable))
    return Settlement(payable=payable, differences=tuple(differences))


def _allowed_price(line: InvoiceLine, order_line: OrderLine, term: Term | None) -> int:
    limit = order_line.unit_price
    if isinstance(term, PriceIncrease):
        limit += apply_bp(limit, term.max_bp)
    return min(line.unit_price, limit)


def _allowed_quantity(
    line: InvoiceLine, order_line: OrderLine, received: int, term: Term | None
) -> int:
    limit = received
    if isinstance(term, ShortDelivery):
        shortfall = order_line.quantity - received
        if shortfall * 10_000 <= term.max_bp * order_line.quantity:
            limit = max(received, order_line.quantity)
    return min(line.quantity, limit)


def _allowed_charge(charge: Charge, term: Term | None) -> int:
    if (
        isinstance(term, PermittedCharge)
        and term.description.casefold() == charge.description.casefold()
    ):
        return min(charge.amount, term.cap)
    return 0


def _total_difference(invoice: Invoice, payable: int) -> Difference:
    return Difference(label="total", billed=format_php(invoice.total), allowed=format_php(payable))


def _classify(invoice: Invoice, order: PurchaseOrder, received: dict[str, int]) -> ExceptionType:
    ordered = {line.sku: line for line in order.lines}
    if invoice.order_number != order.number:
        return ExceptionType.ORDER_NUMBER
    if invoice.charges:
        return ExceptionType.CHARGE
    if any(line.unit_price != ordered[line.sku].unit_price for line in invoice.lines):
        return ExceptionType.UNIT_PRICE
    if any(line.quantity > received.get(line.sku, 0) for line in invoice.lines):
        return ExceptionType.QUANTITY
    if not _adds_up(invoice):
        return ExceptionType.TAX_TOTAL
    return ExceptionType.CLEAN


def _find_order(invoice: Invoice, records: CaseRecords) -> PurchaseOrder | None:
    """The order the invoice names, or else the supplier's only order for the same items."""
    same_items = [
        order
        for order in records.orders
        if order.supplier_id == invoice.supplier_id and _skus(order.lines) == _skus(invoice.lines)
    ]
    for order in same_items:
        if order.number == invoice.order_number:
            return order
    return same_items[0] if len(same_items) == 1 else None


def _skus(lines: tuple[OrderLine, ...] | tuple[InvoiceLine, ...]) -> set[str]:
    return {line.sku for line in lines}


def _goods(invoice: Invoice) -> Counter[tuple[str, int, int]]:
    """What was billed, without the wording or the order of the lines."""
    return Counter((line.sku, line.quantity, line.unit_price) for line in invoice.lines)


def _received(records: CaseRecords, order: PurchaseOrder) -> dict[str, int]:
    received: dict[str, int] = {}
    for receipt in records.receipts:
        if receipt.order_number == order.number:
            for line in receipt.lines:
                received[line.sku] = received.get(line.sku, 0) + line.quantity
    return received


def _adds_up(invoice: Invoice) -> bool:
    billed = sum(line.amount for line in invoice.lines) + sum(c.amount for c in invoice.charges)
    return (
        all(line.amount == line.quantity * line.unit_price for line in invoice.lines)
        and invoice.subtotal == billed
        and invoice.tax == apply_bp(invoice.subtotal, VAT_BP)
        and invoice.total == invoice.subtotal + invoice.tax
    )
