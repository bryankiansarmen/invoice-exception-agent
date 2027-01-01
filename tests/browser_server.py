"""The review server with saved test cases, for the browser tests in invoice-review-web."""

import os
import sys

import psycopg
import uvicorn
from builders import make_records, make_result
from psycopg import sql
from psycopg.conninfo import make_conninfo

from invoice_agent.cases import CaseStore
from invoice_agent.matching import Difference, Settlement
from invoice_agent.models import ExceptionType
from invoice_agent.pdf import render_invoice
from invoice_agent.result import ToolStep
from invoice_agent.server import create_app

DATABASE = "invoice_agent_browser_test"
CLEAN = {
    "payable": 112_000,
    "status": "clean",
    "exception_type": ExceptionType.CLEAN,
    "reason": "",
}
CHARGE_AND_PRICE = Settlement(
    payable=100_800,
    differences=(
        Difference(label="unit_price SKU-1", billed="PHP 100.00", allowed="PHP 90.00"),
        Difference(label="charge Freight", billed="PHP 60.00", allowed="PHP 44.00"),
    ),
)
# The contract is the supplier's, so its text can look like a part of the page.
STEPS = (
    ToolStep(
        name="search_contract",
        arguments={"query": "fuel surcharge"},
        output='{"clause_id":"6.3","text":"<b>Fuel</b> <a href=\\"https://example.com\\">link</a>"}\n'
        '{"clause_id":"A2.1","text":"In 6.3, the cap is PHP 44.00."}',
    ),
    ToolStep(name="search_contract", arguments={"query": "diesel"}, output="[]"),
    ToolStep(
        name="get_clause",
        arguments={"clause_id": "99"},
        output="Error executing tool get_clause: No clause 99. "
        "Use search_contract to find its number.",
    ),
)
STEPS_FOR_A_PERSON = (
    ToolStep(
        name="get_order",
        arguments={"number": "PO-1"},
        output='{"number":"PO-1","supplier_id":"SUP-01","issue_date":"2026-02-01","lines":'
        '[{"sku":"SKU-1","description":"<i>Bolts</i>","quantity":10,"unit_price":"PHP 90.00"}]}',
    ),
    ToolStep(
        name="get_receipts",
        arguments={"order_number": "PO-1"},
        output='{"order_number":"PO-1","received_date":"2026-02-15","lines":'
        '[{"sku":"SKU-1","quantity":10}]}',
    ),
    # The model can repeat what it read in the contract.
    ToolStep(
        name="get_clause",
        arguments={"clause_id": "<u>99</u>"},
        output="Error executing tool get_clause: No clause <u>99</u>. "
        "Use search_contract to find its number.",
    ),
)
CASES = {
    "case-001": {
        "settlement": CHARGE_AND_PRICE,
        "exception_type": ExceptionType.CHARGE,
        "clause_id": "6.3",
        "amended_by": "A2.1",
        "reason": "<b>Capped</b> by 6.3.",
        "steps": STEPS,
    },
    "case-002": {},
    "case-003": {},
    "case-004": CLEAN,
    "case-005": {
        "status": "needs_person",
        "exception_type": None,
        "settlement": None,
        "invoice": None,
        "reason": "The invoice could not be read.",
    },
    "case-006": {},
    "case-007": {},
    "case-008": CLEAN,
    "case-009": {
        "status": "needs_person",
        "settlement": None,
        "reason": "The invoice lists SKU-1 more than once.",
    },
    "case-010": {
        "status": "needs_person",
        "settlement": None,
        "reason": "The model gave no usable answer.",
        "steps": STEPS_FOR_A_PERSON,
    },
}


def empty_database(server: str, database: str) -> str:
    # Dropped at the start, because Playwright kills this program at the end.
    name = sql.Identifier(database)
    with psycopg.connect(server, autocommit=True, connect_timeout=3) as connection:
        connection.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(name))
        connection.execute(sql.SQL("CREATE DATABASE {}").format(name))
    return make_conninfo(server, dbname=database)


def save_cases(store: CaseStore) -> None:
    store.create_tables()
    records = make_records()
    for number, (case_id, changes) in enumerate(CASES.items(), start=1):
        result = make_result(case_id, f"INV-{number}", **changes)
        pdf = render_invoice(result.invoice or make_result().invoice, 0)
        store.save_proposal(records, pdf, result, "prompt", "fake")
    store.change_order("case-006")


def main() -> None:
    server = os.environ.get("TEST_DATABASE_URL")
    if not server:
        sys.exit("Set TEST_DATABASE_URL to run the browser tests.")
    store = CaseStore(empty_database(server, DATABASE))
    save_cases(store)
    uvicorn.run(create_app(store, "Ana"), host="127.0.0.1", port=8017)


if __name__ == "__main__":
    main()
