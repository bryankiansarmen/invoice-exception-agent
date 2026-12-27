"""Recompute an answer from the case and its terms.

This file must not import `generator` or `baseline`, or call `amend`. It does its own rounding for
the same reason.
"""

from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from invoice_agent.models import Case, ExceptionType, PurchaseOrder, Receipt
from invoice_agent.terms import (
    Amendment,
    PermittedCharge,
    PriceIncrease,
    ShortDelivery,
    TaxExempt,
    Term,
)


def solve(
    case: Case, terms: tuple[Term, ...], amendments: tuple[Amendment, ...] = ()
) -> tuple[ExceptionType, int]:
    invoice = case.invoice
    order = _true_order(case)
    received = {line.sku: line.quantity for line in _receipt_for(case, order).lines}
    ordered = {line.sku: line for line in order.lines}
    current = [_as_amended(t, amendments, invoice.issue_date) for t in terms]
    active = [t for t in current if t.start <= invoice.issue_date <= t.end]

    for earlier in case.prior_invoices:
        if earlier.order_number == order.number and earlier.lines == invoice.lines:
            return ExceptionType.DUPLICATE, 0

    subtotal = 0
    for line in invoice.lines:
        allowed_price = ordered[line.sku].unit_price
        quantity = min(line.quantity, received[line.sku])
        for term in active:
            if isinstance(term, PriceIncrease):
                allowed_price += _share(ordered[line.sku].unit_price, term.max_bp)
            if isinstance(term, ShortDelivery):
                shortfall = ordered[line.sku].quantity - received[line.sku]
                if Decimal(shortfall) / ordered[line.sku].quantity <= Decimal(term.max_bp) / 10_000:
                    quantity = line.quantity
        subtotal += min(line.unit_price, allowed_price) * quantity
    for charge in invoice.charges:
        caps = [
            t.cap
            for t in active
            if isinstance(t, PermittedCharge) and t.description == charge.description
        ]
        subtotal += min([charge.amount, *caps]) if caps else 0

    exempt = any(isinstance(t, TaxExempt) for t in active)
    tax_rate = 0 if exempt else 1200
    payable = subtotal + _share(subtotal, tax_rate)

    if invoice.order_number != order.number:
        return ExceptionType.ORDER_NUMBER, payable
    if invoice.charges:
        return ExceptionType.CHARGE, payable
    if any(line.unit_price != ordered[line.sku].unit_price for line in invoice.lines):
        return ExceptionType.UNIT_PRICE, payable
    if any(line.quantity > received[line.sku] for line in invoice.lines):
        return ExceptionType.QUANTITY, payable
    right_tax = _share(invoice.subtotal, tax_rate)
    if invoice.tax != right_tax or invoice.total != invoice.subtotal + right_tax:
        return ExceptionType.TAX_TOTAL, payable
    return ExceptionType.CLEAN, payable


def _as_amended(term: Term, amendments: tuple[Amendment, ...], day: date) -> Term:
    """Take each value from the newest amendment that sets it and has started by `day`."""
    values = term.model_dump()
    for name in values.keys() & {"start", "end", "max_bp", "cap"}:
        started = [
            (a.effective, getattr(a, name))
            for a in amendments
            if a.target == term.clause_id and a.effective <= day and getattr(a, name) is not None
        ]
        if started:
            values[name] = max(started)[1]
    return type(term)(**values)


def _true_order(case: Case) -> PurchaseOrder:
    skus = {line.sku for line in case.invoice.lines}
    (order,) = [o for o in case.orders if {line.sku for line in o.lines} == skus]
    return order


def _receipt_for(case: Case, order: PurchaseOrder) -> Receipt:
    (receipt,) = [r for r in case.receipts if r.order_number == order.number]
    return receipt


def _share(amount: int, bp: int) -> int:
    exact = Decimal(amount) * bp / 10_000
    return int(exact.quantize(Decimal(1), rounding=ROUND_HALF_UP))
