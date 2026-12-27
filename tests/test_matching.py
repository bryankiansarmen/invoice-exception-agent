from datetime import date

import pytest

from invoice_agent.generator import generate
from invoice_agent.matching import Difference, match_invoice, settle
from invoice_agent.models import (
    CaseRecords,
    Charge,
    Contract,
    ExceptionType,
    Invoice,
    InvoiceLine,
    OrderLine,
    PurchaseOrder,
    Receipt,
    ReceiptLine,
)
from invoice_agent.money import with_tax
from invoice_agent.terms import PermittedCharge, PriceIncrease, ShortDelivery, TaxExempt, amend

CASES = generate(7)
ISSUED = date(2026, 6, 15)
DATES = {"clause_id": "14.2", "start": date(2026, 1, 1), "end": date(2026, 12, 31)}
PRICE = 100_000


def _deciding_term(case, answer):
    if answer.clause_id is None:
        return None
    (term,) = [t for t in answer.terms if t.clause_id == answer.clause_id]
    return amend(term, answer.amendments, case.invoice.issue_date)


def _settled(*, price=PRICE, billed=100, received=100, charges=(), added=0, term=None):
    """Settle an invoice for an order of 100 boxes at PHP 1,000.00."""
    line = InvoiceLine(
        sku="BLT-010",
        description="Hex bolt",
        quantity=billed,
        unit_price=price,
        amount=billed * price,
    )
    subtotal = line.amount + sum(c.amount for c in charges)
    total = with_tax(subtotal)
    invoice = Invoice(
        number="INV-1",
        supplier_id="SUP-01",
        supplier_name="Supplier",
        order_number="PO-1",
        issue_date=ISSUED,
        lines=(line,),
        charges=charges,
        subtotal=subtotal,
        tax=total - subtotal,
        total=total + added,
    )
    order_line = OrderLine(sku="BLT-010", description="Hex bolt", quantity=100, unit_price=PRICE)
    records = CaseRecords(
        orders=(
            PurchaseOrder(
                number="PO-1", supplier_id="SUP-01", issue_date=ISSUED, lines=(order_line,)
            ),
        ),
        receipts=(
            Receipt(
                order_number="PO-1",
                received_date=ISSUED,
                lines=(ReceiptLine(sku="BLT-010", quantity=received),),
            ),
        ),
        contract=Contract(contract_id="CTR-01", supplier_id="SUP-01", clauses=()),
        prior_invoices=(),
    )
    return settle(invoice, match_invoice(invoice, records), term)


def test_the_deciding_term_gives_the_right_amount_in_every_case():
    for case, answer in CASES:
        match = match_invoice(case.invoice, case.records)
        term = _deciding_term(case, answer)
        assert settle(case.invoice, match, term).payable == answer.payable, answer


def test_only_exempt_cases_are_mistaken_for_clean():
    wrong = [
        answer.variant
        for case, answer in CASES
        if match_invoice(case.invoice, case.records).exception_type is not answer.exception_type
    ]
    assert wrong == ["exempt"] * 7


def test_an_active_increase_allows_a_price_up_to_its_limit():
    settled = _settled(price=115_000, term=PriceIncrease(**DATES, max_bp=1000))
    assert settled.payable == 12_320_000
    assert settled.differences == (
        Difference(label="unit_price BLT-010", billed="PHP 1,150.00", allowed="PHP 1,100.00"),
    )


def test_an_increase_that_ended_the_day_before_does_not_count():
    dates = DATES | {"end": date(2026, 6, 14)}
    settled = _settled(price=115_000, term=PriceIncrease(**dates, max_bp=1000))
    assert settled.payable == 11_200_000
    assert settled.differences[0].allowed == "PHP 1,000.00"


def test_a_permitted_charge_covers_only_the_charge_it_names():
    charges = (Charge(description="Fuel surcharge", amount=50_000),)
    freight = _settled(
        charges=charges, term=PermittedCharge(**DATES, description="Freight", cap=90_000)
    )
    assert freight.payable == 11_200_000
    assert freight.differences == (
        Difference(label="charge Fuel surcharge", billed="PHP 500.00", allowed="PHP 0.00"),
    )
    fuel = _settled(
        charges=charges, term=PermittedCharge(**DATES, description="fuel surcharge", cap=40_000)
    )
    assert fuel.payable == with_tax(10_040_000)


@pytest.mark.parametrize(("received", "paid"), [(92, 100), (91, 91)])
def test_a_short_delivery_is_paid_in_full_up_to_the_limit(received, paid):
    settled = _settled(received=received, term=ShortDelivery(**DATES, max_bp=800))
    assert settled.payable == with_tax(paid * PRICE)
    assert settled.differences == (
        Difference(label="quantity BLT-010", billed="100", allowed=str(paid)),
    )


def test_a_short_delivery_term_never_pays_for_more_than_was_ordered():
    settled = _settled(billed=150, received=95, term=ShortDelivery(**DATES, max_bp=800))
    assert settled.payable == with_tax(100 * PRICE)


def test_an_exemption_removes_the_tax():
    assert _settled(added=100, term=TaxExempt(**DATES)).payable == 100 * PRICE


def test_a_wrong_printed_total_is_shown_as_one_difference():
    assert _settled(added=100_000).differences == (
        Difference(label="total", billed="PHP 113,000.00", allowed="PHP 112,000.00"),
    )


def test_a_clean_invoice_has_no_differences():
    assert _settled().differences == ()


def test_a_duplicate_owes_nothing():
    case = next(c for c, a in CASES if a.exception_type is ExceptionType.DUPLICATE)
    settled = settle(case.invoice, match_invoice(case.invoice, case.records))
    assert settled.payable == 0
    assert [d.label for d in settled.differences] == ["total"]


def _reworded(line):
    return line.model_copy(update={"description": line.description.lower() + "."})


def test_a_duplicate_is_found_whatever_its_wording_or_line_order():
    for case, answer in CASES:
        if answer.exception_type is ExceptionType.DUPLICATE:
            lines = tuple(_reworded(line) for line in reversed(case.invoice.lines))
            invoice = case.invoice.model_copy(update={"lines": lines})
            found = match_invoice(invoice, case.records).exception_type
            assert found is ExceptionType.DUPLICATE, case.case_id
