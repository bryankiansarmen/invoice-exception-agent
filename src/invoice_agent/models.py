"""Case records. Amounts are whole centavos."""

from datetime import date
from enum import StrEnum

from invoice_agent.base import Clause, Record, Split
from invoice_agent.terms import Amendment, Term


class ExceptionType(StrEnum):
    """The discrepancy to explain, even when a clause makes the invoice payable as billed."""

    CLEAN = "clean"
    UNIT_PRICE = "unit_price"
    QUANTITY = "quantity"
    DUPLICATE = "duplicate"
    ORDER_NUMBER = "order_number"
    TAX_TOTAL = "tax_total"
    CHARGE = "charge"


class InvoiceLine(Record):
    sku: str
    description: str
    quantity: int
    unit_price: int
    amount: int


class Charge(Record):
    description: str
    amount: int


class Invoice(Record):
    number: str
    supplier_id: str
    supplier_name: str
    order_number: str | None
    issue_date: date
    lines: tuple[InvoiceLine, ...]
    charges: tuple[Charge, ...]
    subtotal: int
    tax: int
    total: int


class OrderLine(Record):
    sku: str
    description: str
    quantity: int
    unit_price: int


class PurchaseOrder(Record):
    number: str
    supplier_id: str
    issue_date: date
    lines: tuple[OrderLine, ...]


class ReceiptLine(Record):
    sku: str
    quantity: int


class Receipt(Record):
    order_number: str
    received_date: date
    lines: tuple[ReceiptLine, ...]


class Contract(Record):
    contract_id: str
    supplier_id: str
    clauses: tuple[Clause, ...]


class CaseRecords(Record):
    """What the buyer has on file. It leaves out the invoice, which has to be read from the PDF."""

    orders: tuple[PurchaseOrder, ...]
    receipts: tuple[Receipt, ...]
    contract: Contract
    prior_invoices: tuple[Invoice, ...]


class Case(Record):
    case_id: str
    layout: int
    invoice: Invoice
    orders: tuple[PurchaseOrder, ...]
    receipts: tuple[Receipt, ...]
    contract: Contract
    prior_invoices: tuple[Invoice, ...]

    @property
    def records(self) -> CaseRecords:
        return CaseRecords(
            orders=self.orders,
            receipts=self.receipts,
            contract=self.contract,
            prior_invoices=self.prior_invoices,
        )


class Answer(Record):
    case_id: str
    split: Split
    variant: str
    exception_type: ExceptionType
    payable: int
    needs_contract: bool
    clause_id: str | None
    # The amendment in effect on that clause, if there is one.
    amended_by: str | None
    # As first written, before any amendment.
    terms: tuple[Term, ...]
    amendments: tuple[Amendment, ...]


class Prediction(Record):
    case_id: str
    exception_type: ExceptionType
    payable: int
