from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier, Thread

import psycopg
import pytest
from fakes import FakeEmbedder, FakeReranker
from psycopg.rows import dict_row

from invoice_agent.base import Clause
from invoice_agent.cases import CaseError, CaseStore, OrderChange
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


def _approve(store, saved):
    return store.approve(saved.case_id, saved.proposal.proposal_id, "Ana")


def _edit(store, saved, amount=90_000, reason="Agreed by phone."):
    return store.edit(saved.case_id, saved.proposal.proposal_id, "Ana", amount, reason)


def _reject(store, saved, reason="Not ours."):
    return store.reject(saved.case_id, saved.proposal.proposal_id, "Ana", reason)


ACTIONS = pytest.mark.parametrize("act", [_approve, _edit, _reject])
PAYING = pytest.mark.parametrize("act", [_approve, _edit])


def _assert_undecided(store, url, case_id="case-001"):
    assert store.load(case_id).status == "waiting"
    for table in ("decisions", "postings"):
        assert case_id not in [row["case_id"] for row in _rows(url, table)]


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


@pytest.mark.parametrize("table", ["proposals", "decisions", "postings", "log"])
@pytest.mark.parametrize(
    "sql", ["UPDATE {} SET case_id = case_id", "DELETE FROM {}", "TRUNCATE {} CASCADE"]
)
def test_the_database_refuses_changes(store, database_url, table, sql):
    _approve(store, _save(store))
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


def test_approving_posts_the_proposed_amount(store, database_url):
    saved = _save(store)
    assert _approve(store, saved) == "posted"
    (posting,) = _rows(database_url, "postings")
    assert (posting["amount"], posting["supplier_id"], posting["invoice_number"]) == (
        100_800,
        "SUP-01",
        "INV-7",
    )
    (decision,) = _rows(database_url, "decisions")
    assert (decision["action"], decision["amount"], decision["reviewer"]) == (
        "approved",
        100_800,
        "Ana",
    )
    after = store.load("case-001")
    assert after.status == "posted" and not after.needs_processing
    assert [(e.event, e.reviewer) for e in after.log] == [
        ("proposed", None),
        ("approved", "Ana"),
        ("posted", "Ana"),
    ]
    proposal_id = saved.proposal.proposal_id
    assert [e.details for e in after.log[1:]] == [
        {"proposal_id": proposal_id, "amount": 100_800, "reason": ""},
        {"amount": 100_800, "invoice_number": "INV-7"},
    ]


def test_approving_nothing_to_pay_closes_the_case(store, database_url):
    assert _approve(store, _save(store, payable=0)) == "closed"
    assert _rows(database_url, "postings") == []
    after = store.load("case-001")
    assert after.status == "closed"
    assert [e.event for e in after.log] == ["proposed", "approved", "closed"]


def test_editing_posts_the_new_amount(store, database_url):
    assert _edit(store, _save(store)) == "posted"
    (decision,), (posting,) = _rows(database_url, "decisions"), _rows(database_url, "postings")
    assert (decision["action"], decision["reason"]) == ("edited", "Agreed by phone.")
    assert decision["amount"] == posting["amount"] == 90_000


def test_editing_gives_an_amount_to_a_case_without_one(store, database_url):
    saved = _save(store, status="needs_person", settlement=None)
    assert _edit(store, saved) == "posted"
    assert _rows(database_url, "postings")[0]["amount"] == 90_000


def test_rejecting_posts_nothing(store, database_url):
    assert _reject(store, _save(store)) == "rejected"
    (decision,) = _rows(database_url, "decisions")
    assert (decision["action"], decision["amount"]) == ("rejected", None)
    assert _rows(database_url, "postings") == []
    after = store.load("case-001")
    assert after.status == "rejected"
    assert [e.event for e in after.log] == ["proposed", "rejected"]


@pytest.mark.parametrize("amount", [-1, 112_001])
def test_an_edited_amount_stays_within_the_billed_total(store, database_url, amount):
    saved = _save(store)
    with pytest.raises(CaseError, match="billed total"):
        _edit(store, saved, amount)
    _assert_undecided(store, database_url)


@pytest.mark.parametrize(("amount", "status"), [(0, "closed"), (112_000, "posted")])
def test_the_limits_of_an_edited_amount_are_accepted(store, amount, status):
    assert _edit(store, _save(store), amount) == status


def test_a_proposal_above_the_billed_total_cannot_be_approved(store, database_url):
    saved = _save(store, payable=112_001)
    with pytest.raises(CaseError, match="billed total"):
        _approve(store, saved)
    _assert_undecided(store, database_url)


def test_a_case_without_an_amount_cannot_be_approved(store, database_url):
    saved = _save(store, status="needs_person", settlement=None)
    with pytest.raises(CaseError, match="no proposed amount"):
        _approve(store, saved)
    _assert_undecided(store, database_url)


def test_an_unreadable_invoice_can_only_be_rejected(store, database_url):
    saved = _save(store, status="needs_person", settlement=None, invoice=None)
    for act in (_approve, _edit):
        with pytest.raises(CaseError, match="can only be rejected"):
            act(store, saved)
    _assert_undecided(store, database_url)
    assert _reject(store, saved) == "rejected"


@pytest.mark.parametrize("reason", ["", " \0 "])
def test_editing_and_rejecting_need_a_reason(store, database_url, reason):
    saved = _save(store)
    with pytest.raises(CaseError, match="Give a reason"):
        _edit(store, saved, reason=reason)
    with pytest.raises(CaseError, match="Give a reason"):
        _reject(store, saved, reason)
    _assert_undecided(store, database_url)


def test_text_the_database_cannot_hold_is_replaced(store, database_url):
    saved = _save(store)
    store.reject("case-001", saved.proposal.proposal_id, "A\0na", "Not\0ours \ud800")
    (decision,) = _rows(database_url, "decisions")
    assert (decision["reviewer"], decision["reason"]) == ("A na", "Not ours ?")


def test_a_blank_reviewer_is_refused(store, database_url):
    saved = _save(store)
    with pytest.raises(CaseError, match="reviewer"):
        store.approve("case-001", saved.proposal.proposal_id, " \0")
    _assert_undecided(store, database_url)


@ACTIONS
@pytest.mark.parametrize(
    ("first", "status"),
    [
        (_approve, "posted"),
        (lambda store, saved: _edit(store, saved, 0), "closed"),
        (_reject, "rejected"),
    ],
)
def test_a_decided_case_cannot_be_decided_again(store, database_url, first, status, act):
    saved = _save(store)
    assert first(store, saved) == status
    before = store.load("case-001"), _rows(database_url, "postings")
    with pytest.raises(CaseError, match=f"is already {status}"):
        act(store, saved)
    assert (store.load("case-001"), _rows(database_url, "postings")) == before


@ACTIONS
def test_an_older_proposal_cannot_be_decided(store, database_url, act):
    old = _save(store)
    _change_records(database_url, _records(quantity=11))
    _save(store, records=_records(quantity=11))
    with pytest.raises(CaseError, match="newer proposal"):
        act(store, old)
    _assert_undecided(store, database_url)


def test_a_proposal_of_another_case_cannot_be_decided(store, database_url):
    _save(store)
    other = _save(store, "case-002", number="INV-8")
    with pytest.raises(CaseError, match="case-001 has no proposal"):
        store.approve("case-001", other.proposal.proposal_id, "Ana")
    _assert_undecided(store, database_url)


def test_an_unknown_case_cannot_be_decided(store):
    with pytest.raises(CaseError, match="case-999"):
        store.approve("case-999", 1, "Ana")


@PAYING
def test_changed_records_stop_the_approval(store, database_url, act):
    saved = _save(store)
    _change_records(database_url, _records(quantity=11))
    assert act(store, saved) == "outdated"
    assert _rows(database_url, "decisions") == _rows(database_url, "postings") == []
    after = store.load("case-001")
    assert after.status == "outdated"
    assert (after.log[-1].event, after.log[-1].reviewer) == ("outdated", "Ana")
    with pytest.raises(CaseError, match="invoice-agent process"):
        act(store, saved)


def test_changed_records_do_not_stop_a_rejection(store, database_url):
    saved = _save(store)
    _change_records(database_url, _records(quantity=11))
    assert _reject(store, saved) == "rejected"


@PAYING
def test_an_invoice_is_posted_once(store, database_url, act):
    _approve(store, _save(store))
    again = _save(store, "case-002", number="inv-7")
    with pytest.raises(CaseError, match="already been posted"):
        act(store, again)
    _assert_undecided(store, database_url, "case-002")
    assert len(store.load("case-002").log) == 1


def test_two_suppliers_can_use_the_same_number(store):
    assert _approve(store, _save(store)) == "posted"
    assert _approve(store, _save(store, "case-002", supplier_id="SUP-02")) == "posted"


@PAYING
def test_an_earlier_invoice_with_the_same_number_stops_a_payment(store, database_url, act):
    saved = _save(store, records=_records(prior=[_invoice("inv-7")]))
    with pytest.raises(CaseError, match="earlier invoice"):
        act(store, saved)
    _assert_undecided(store, database_url)
    assert _edit(store, saved, 0) == "closed"


def test_other_earlier_invoices_do_not_stop_a_payment(store):
    prior = [_invoice("INV-6"), _invoice("INV-7", supplier_id="SUP-02")]
    assert _approve(store, _save(store, records=_records(prior=prior))) == "posted"


def test_two_approvals_at_once_give_one_posting(store, database_url):
    saved = _save(store)
    barrier = Barrier(2)
    outcomes = []

    def approve():
        barrier.wait()
        try:
            outcomes.append(_approve(store, saved))
        except CaseError as error:
            outcomes.append(str(error))

    threads = [Thread(target=approve) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(outcomes) == 2 and outcomes.count("posted") == 1
    assert any("is already posted" in outcome for outcome in outcomes)
    assert len(_rows(database_url, "postings")) == len(_rows(database_url, "decisions")) == 1


def test_a_failure_halfway_changes_nothing(store, database_url):
    saved = _save(store)
    _execute(
        database_url,
        """
        CREATE FUNCTION fail() RETURNS trigger LANGUAGE plpgsql AS
            $$ BEGIN RAISE EXCEPTION 'The disk is full'; END $$;
        CREATE TRIGGER fail BEFORE INSERT ON invoice_agent.log
            FOR EACH ROW WHEN (NEW.event = 'posted') EXECUTE FUNCTION fail();
        """,
    )
    with pytest.raises(CaseError, match="The disk is full") as caught:
        _approve(store, saved)
    # The database is running, so starting it would not help.
    assert "docker" not in str(caught.value) and "again" in str(caught.value)
    _assert_undecided(store, database_url)
    assert len(store.load("case-001").log) == 1
    _execute(database_url, "DROP TRIGGER fail ON invoice_agent.log")
    assert _approve(store, saved) == "posted"


def _post_directly(url, amount):
    sql = "INSERT INTO invoice_agent.postings VALUES ('case-001', %s, 'SUP-01', 'INV-7')"
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        _execute(url, sql, (amount,))


def test_the_database_refuses_a_posting_without_an_approval(store, database_url):
    _save(store)
    _post_directly(database_url, 100_800)


def test_the_database_refuses_another_amount(store, database_url):
    _edit(store, _save(store), 0)
    _post_directly(database_url, 5)


def test_the_database_refuses_a_posting_for_a_rejected_case(store, database_url):
    _reject(store, _save(store))
    _post_directly(database_url, 100_800)


def test_the_database_refuses_an_amount_on_a_rejection(store, database_url):
    proposal_id = _save(store).proposal.proposal_id
    sql = (
        "INSERT INTO invoice_agent.decisions "
        "(case_id, proposal_id, action, amount, reason, reviewer) "
        "VALUES ('case-001', %s, 'rejected', 5, 'Not ours.', 'Ana')"
    )
    with pytest.raises(psycopg.errors.CheckViolation):
        _execute(database_url, sql, (proposal_id,))


def test_creating_tables_that_exist_does_not_wait_for_a_decision(store, database_url):
    _save(store)
    with psycopg.connect(database_url) as other:
        other.execute("LOCK TABLE invoice_agent.decisions, invoice_agent.log IN ROW EXCLUSIVE MODE")
        CaseStore(f"{database_url} options='-c lock_timeout=500'").create_tables()


def test_tables_can_be_created_by_several_programs_at_once(database_url):
    with ThreadPoolExecutor(8) as pool:
        for created in [pool.submit(CaseStore(database_url).create_tables) for _ in range(8)]:
            created.result()
    assert CaseStore(database_url).summaries() == []


def test_changing_an_order(store):
    _save(store)
    change = OrderChange(order_number="PO-1", sku="SKU-1", before=10, after=11)
    assert store.change_order("case-001") == change
    saved = store.load("case-001")
    assert saved.records == _records(quantity=11) and saved.proposal.records == _records()
    assert saved.status == "waiting" and saved.needs_processing
    assert (saved.log[-1].event, saved.log[-1].details) == ("order_changed", change.model_dump())
    assert _approve(store, saved) == "outdated"


def test_the_order_that_the_invoice_names_is_changed(store):
    first, *_ = _records().orders
    named = first.model_copy(update={"number": "PO-2"})
    records = _records().model_copy(update={"orders": (first, named)})
    invoice = _invoice().model_copy(update={"order_number": "PO-2"})
    _save(store, records=records, invoice=invoice)
    assert store.change_order("case-001").order_number == "PO-2"
    assert store.load("case-001").records.orders[0] == first


@pytest.mark.parametrize("invoice", [None, _invoice().model_copy(update={"order_number": "PO-9"})])
def test_the_first_order_is_changed_if_none_is_named(store, invoice):
    _save(store, status="needs_person", settlement=None, invoice=invoice)
    assert store.change_order("case-001").order_number == "PO-1"


def test_a_case_without_orders_has_none_to_change(store):
    _save(store, records=_records().model_copy(update={"orders": ()}))
    with pytest.raises(CaseError, match="no order"):
        store.change_order("case-001")


@ACTIONS
def test_a_decided_case_keeps_its_order(store, act):
    saved = _save(store)
    status = act(store, saved)
    with pytest.raises(CaseError, match=f"is already {status}"):
        store.change_order("case-001")
    assert store.load("case-001").records == _records()
