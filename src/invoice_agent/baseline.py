"""Rules-only predictions. This baseline never reads the contract."""

from invoice_agent.models import (
    Case,
    ExceptionType,
    Invoice,
    InvoiceLine,
    OrderLine,
    Prediction,
    PurchaseOrder,
)
from invoice_agent.money import VAT_BP, apply_bp, with_tax


def predict(case: Case) -> Prediction:
    exception_type, payable = _decide(case)
    return Prediction(case_id=case.case_id, exception_type=exception_type, payable=payable)


def _decide(case: Case) -> tuple[ExceptionType, int]:
    invoice = case.invoice
    order = _find_order(case)
    if order is None:
        return ExceptionType.ORDER_NUMBER, 0
    if any(
        earlier.order_number == order.number and earlier.lines == invoice.lines
        for earlier in case.prior_invoices
    ):
        return ExceptionType.DUPLICATE, 0

    ordered = {line.sku: line for line in order.lines}
    received = _received(case, order)
    payable = with_tax(
        sum(
            ordered[line.sku].unit_price * min(line.quantity, received.get(line.sku, 0))
            for line in invoice.lines
        )
    )
    return _classify(invoice, order, ordered, received), payable


def _classify(
    invoice: Invoice,
    order: PurchaseOrder,
    ordered: dict[str, OrderLine],
    received: dict[str, int],
) -> ExceptionType:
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


def _find_order(case: Case) -> PurchaseOrder | None:
    """The order the invoice names, or else the supplier's only order for the same items."""
    same_items = [
        order
        for order in case.orders
        if order.supplier_id == case.invoice.supplier_id
        and _skus(order.lines) == _skus(case.invoice.lines)
    ]
    for order in same_items:
        if order.number == case.invoice.order_number:
            return order
    return same_items[0] if len(same_items) == 1 else None


def _skus(lines: tuple[OrderLine, ...] | tuple[InvoiceLine, ...]) -> set[str]:
    return {line.sku for line in lines}


def _received(case: Case, order: PurchaseOrder) -> dict[str, int]:
    received: dict[str, int] = {}
    for receipt in case.receipts:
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
