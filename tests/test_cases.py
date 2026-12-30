from datetime import date

import psycopg
import pytest
from fakes import FakeEmbedder, FakeReranker
from psycopg.rows import dict_row

from invoice_agent.base import Clause
from invoice_agent.cases import CaseError, CaseStore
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
from invoice_agent.run import Result
from invoice_agent.search import ClauseIndex

OFF = "postgresql://postgres:postgres@127.0.0.1:1/postgres"
PDF = b"%PDF"


def _invoice(number="INV-7", supplier_id="SUP-01", total=112_000):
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


def _records(quantity=10, prior=()):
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
        clauses=(Clause(clause_id="6.3", text="Freight is owed up to a cap."),),
    )
    return CaseRecords(
        orders=(order,), receipts=(receipt,), contract=contract, prior_invoices=tuple(prior)
    )


def _result(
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
        "invoice": _invoice(number, supplier_id, total),
        "model_calls": 2,
        "input_tokens": 200,
        "output_tokens": 20,
        "model_seconds": 1.5,
    }
    return Result(**values | changes)


def _save(store, case_id="case-001", records=None, **changes):
    result = _result(case_id, **changes)
    store.save_proposal(records or _records(), PDF, result, "prompt", "fake")
    return store.load(case_id)


def _execute(url, sql, values=()):
    with psycopg.connect(url) as connection:
        connection.execute(sql, values)


def _rows(url, table):
    with psycopg.connect(url, row_factory=dict_row) as connection:
        return connection.execute(f"SELECT * FROM invoice_agent.{table}").fetchall()


def _change_records(url, records, case_id="case-001"):
    """Change what is on file without the program noticing."""
    sql = "UPDATE invoice_agent.cases SET records = %s WHERE case_id = %s"
    _execute(url, sql, (records.model_dump_json(), case_id))


@pytest.fixture
def store(database_url):
    store = CaseStore(database_url)
    store.create_tables()
    return store


def test_a_saved_case_reads_back_unchanged(store):
    saved = _save(store)
    assert (saved.case_id, saved.status) == ("case-001", "waiting")
    assert (saved.records, saved.pdf) == (_records(), PDF)
    assert saved.proposal.result == _result() and saved.proposal.records == _records()
    assert (saved.proposal.method, saved.proposal.model) == ("prompt", "fake")
    (entry,) = saved.log
    assert (entry.event, entry.reviewer) == ("proposed", None)
    assert entry.details == {
        "proposal_id": saved.proposal.proposal_id,
        "status": "proposed",
        "payable": 100_800,
    }
    assert not saved.needs_processing


def test_a_saved_case_survives_a_restart(store, database_url):
    saved = _save(store)
    again = CaseStore(database_url)
    again.create_tables()
    assert again.load("case-001") == saved


def test_a_case_without_an_amount_is_saved(store):
    saved = _save(store, status="needs_person", settlement=None, invoice=None, exception_type=None)
    assert saved.proposal.result.settlement is None and saved.log[0].details["payable"] is None


def test_summaries_show_the_latest_result_in_order(store, database_url):
    assert store.summaries() == []
    _save(store, "case-002", number="INV-8")
    _save(store)
    _change_records(database_url, _records(quantity=11))
    _save(store, records=_records(quantity=11), payable=5)
    found = [(s.case_id, s.status, s.result.settlement.payable) for s in store.summaries()]
    assert found == [("case-001", "waiting", 5), ("case-002", "waiting", 100_800)]


def test_a_case_is_saved_once(store):
    _save(store)
    with pytest.raises(CaseError, match="already saved"):
        _save(store)
    assert len(store.load("case-001").log) == 1


def test_records_that_changed_while_processing_are_noticed(store, database_url):
    _save(store)
    _change_records(database_url, _records(quantity=11))
    with pytest.raises(CaseError, match="changed while"):
        _save(store)
    assert len(store.load("case-001").log) == 1


def test_changed_records_need_processing(store, database_url):
    old = _save(store)
    _change_records(database_url, _records(quantity=11))
    changed = store.load("case-001")
    assert changed.needs_processing and changed.proposal == old.proposal
    new = _save(store, records=_records(quantity=11))
    assert not new.needs_processing and new.status == "waiting"
    assert new.proposal.proposal_id > old.proposal.proposal_id


def test_an_outdated_case_waits_again_after_processing(store, database_url):
    _save(store)
    _execute(database_url, "UPDATE invoice_agent.cases SET status = 'outdated'")
    assert store.load("case-001").needs_processing
    assert _save(store).status == "waiting"


@pytest.mark.parametrize("status", ["posted", "closed", "rejected"])
def test_a_decided_case_is_never_processed_again(store, database_url, status):
    _save(store)
    _execute(database_url, "UPDATE invoice_agent.cases SET status = %s", (status,))
    _change_records(database_url, _records(quantity=11))
    assert not store.load("case-001").needs_processing
    with pytest.raises(CaseError, match="already saved"):
        _save(store, records=_records(quantity=11))
    assert store.load("case-001").status == status


def test_a_nul_in_the_reason_is_kept(store):
    assert _save(store, reason="a\0b").proposal.result.reason == "a\0b"


@pytest.mark.parametrize("table", ["proposals", "log"])
@pytest.mark.parametrize(
    "sql", ["UPDATE {} SET case_id = case_id", "DELETE FROM {}", "TRUNCATE {} CASCADE"]
)
def test_the_database_refuses_changes(store, database_url, table, sql):
    _save(store)
    before = _rows(database_url, table)
    with pytest.raises(psycopg.errors.RaiseException, match="cannot be changed"):
        _execute(database_url, sql.format(f"invoice_agent.{table}"))
    assert before and _rows(database_url, table) == before


def _build_index(url):
    index = ClauseIndex(url, FakeEmbedder(), FakeReranker())
    return index.build({"case-001": _records().contract})


def test_building_the_search_index_keeps_cases(store, database_url):
    saved = _save(store)
    _build_index(database_url)
    assert store.load("case-001") == saved


def test_clearing_removes_cases_and_keeps_the_search_index(store, database_url):
    _build_index(database_url)
    _save(store)
    assert store.clear() == 1
    assert len(_rows(database_url, "clauses")) == 1
    store.create_tables()
    assert store.summaries() == []


def test_reading_before_anything_is_saved_is_explained(database_url):
    with pytest.raises(CaseError, match="invoice-agent process"):
        CaseStore(database_url).summaries()


def test_a_database_that_is_off_is_explained():
    with pytest.raises(CaseError, match="docker compose up -d"):
        CaseStore(OFF).create_tables()


def test_an_unknown_case(store):
    assert store.find("case-999") is None
    with pytest.raises(CaseError, match="case-999"):
        store.load("case-999")
