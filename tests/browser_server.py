"""The review server with saved test cases, for the browser tests in invoice-review-web."""

import os
import sys

import psycopg
import uvicorn
from builders import make_records, make_result
from psycopg import sql
from psycopg.conninfo import make_conninfo

from invoice_agent.cases import CaseStore
from invoice_agent.models import ExceptionType
from invoice_agent.pdf import render_invoice
from invoice_agent.server import create_app

DATABASE = "invoice_agent_browser_test"
CLEAN = {
    "payable": 112_000,
    "status": "clean",
    "exception_type": ExceptionType.CLEAN,
    "reason": "",
}
CASES = {
    "case-001": {
        "exception_type": ExceptionType.CHARGE,
        "clause_id": "6.3",
        "amended_by": "A2.1",
        "reason": "<b>Capped</b> by 6.3.",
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
}


def empty_database(server: str) -> str:
    # Dropped at the start, because Playwright kills this program at the end.
    name = sql.Identifier(DATABASE)
    with psycopg.connect(server, autocommit=True, connect_timeout=3) as connection:
        connection.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(name))
        connection.execute(sql.SQL("CREATE DATABASE {}").format(name))
    return make_conninfo(server, dbname=DATABASE)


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
    store = CaseStore(empty_database(server))
    save_cases(store)
    uvicorn.run(create_app(store, "Ana"), host="127.0.0.1", port=8017)


if __name__ == "__main__":
    main()
