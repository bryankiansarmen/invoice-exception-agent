"""A small invoice with its records and result, and ways to save them as a case."""

from datetime import date

import psycopg
from old_tables import OLD_TABLES

from invoice_agent.base import Clause
from invoice_agent.matching import Difference, Settlement
from invoice_agent.models import (
    CaseRecords,
    Contract,
    ExceptionType,
    Invoice,
    InvoiceLine,
    OrderLine,
    PurchaseOrder,
    Receipt,
    ReceiptLine,
)
from invoice_agent.result import Result

OFF = "postgresql://postgres:postgres@127.0.0.1:1/postgres"
PDF = b"%PDF"


def make_invoice(number="INV-7", supplier_id="SUP-01", total=112_000):
    line = InvoiceLine(
        sku="SKU-1", description="Bolts", quantity=10, unit_price=10_000, amount=100_000
    )
    return Invoice(
        number=number,
        supplier_id=supplier_id,
        supplier_name="Acme",
        order_number="PO-1",
        issue_date=date(2026, 3, 1),
        lines=(line,),
        charges=(),
        subtotal=100_000,
        tax=12_000,
        total=total,
    )


def make_records(quantity=10, prior=()):
    line = OrderLine(sku="SKU-1", description="Bolts", quantity=quantity, unit_price=9_000)
    order = PurchaseOrder(
        number="PO-1", supplier_id="SUP-01", issue_date=date(2026, 2, 1), lines=(line,)
    )
    receipt = Receipt(
        order_number="PO-1",
        received_date=date(2026, 2, 15),
        lines=(ReceiptLine(sku="SKU-1", quantity=10),),
    )
    contract = Contract(
        contract_id="CTR-01",
        supplier_id="SUP-01",
        clauses=(
            Clause(clause_id="6.3", text="Freight is owed up to a cap."),
            Clause(clause_id="A2.1", text="In 6.3, the cap is PHP 44.00."),
        ),
    )
    return CaseRecords(
        orders=(order,), receipts=(receipt,), contract=contract, prior_invoices=tuple(prior)
    )


def make_result(
    case_id="case-001",
    number="INV-7",
    supplier_id="SUP-01",
    total=112_000,
    payable=100_800,
    **changes,
):
    difference = Difference(label="unit_price SKU-1", billed="PHP 100.00", allowed="PHP 90.00")
    values = {
        "case_id": case_id,
        "status": "proposed",
        "exception_type": ExceptionType.UNIT_PRICE,
        "settlement": Settlement(payable=payable, differences=(difference,)),
        "reason": "None fits.",
        "invoice": make_invoice(number, supplier_id, total),
        "model_calls": 2,
        "input_tokens": 200,
        "output_tokens": 20,
        "model_seconds": 1.5,
    }
    return Result(**values | changes)


def save_case(store, case_id="case-001", records=None, **changes):
    result = make_result(case_id, **changes)
    store.save_proposal(records or make_records(), PDF, result, "prompt", "fake")
    return store.load(case_id)


def change_records(url, records, case_id="case-001"):
    """Change what is on file without the program noticing."""
    sql = "UPDATE invoice_agent.cases SET records = %s WHERE case_id = %s"
    with psycopg.connect(url) as connection:
        connection.execute(sql, (records.model_dump_json(), case_id))


def save_old_cases(url):
    """Cases from the version before. case-001 is posted, and case-002 waits."""
    records, result = make_records().model_dump_json(), make_result()
    with psycopg.connect(url) as connection:
        connection.execute(OLD_TABLES)
        for number, (case_id, status) in enumerate(
            [("case-001", "posted"), ("case-002", "waiting")], start=1
        ):
            invoice = make_invoice(number=f"INV-{number}")
            proposed = result.model_copy(update={"case_id": case_id, "invoice": invoice})
            connection.execute(
                "INSERT INTO invoice_agent.cases VALUES (%s, %s, %s, %s)",
                (case_id, status, records, PDF),
            )
            connection.execute(
                "INSERT INTO invoice_agent.proposals (case_id, method, model, records, result) "
                "VALUES (%s, 'prompt', 'fake', %s, %s)",
                (case_id, records, proposed.model_dump_json()),
            )
            connection.execute(
                "INSERT INTO invoice_agent.log (case_id, event, details) "
                "VALUES (%s, 'proposed', '{}')",
                (case_id,),
            )
        connection.execute(
            "INSERT INTO invoice_agent.decisions "
            "VALUES ('case-001', 1, 'approved', 100800, '', 'Ana')"
        )
        connection.execute(
            "INSERT INTO invoice_agent.postings VALUES ('case-001', 100800, 'SUP-01', 'INV-1')"
        )
