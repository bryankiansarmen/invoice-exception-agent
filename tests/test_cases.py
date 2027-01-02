from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Thread

import psycopg
import pytest
from builders import (
    OFF,
    PDF,
    change_records,
    make_invoice,
    make_records,
    make_result,
    save_case,
    save_old_cases,
)
from fakes import FakeEmbedder, FakeReranker
from psycopg.rows import dict_row

from invoice_agent.cases import (
    CaseError,
    CaseStore,
    DatabaseProblem,
    NoTables,
    NotSaved,
    OrderChange,
    Posting,
)
from invoice_agent.result import ToolStep
from invoice_agent.search import ClauseIndex


def _execute(url, sql, values=()):
    with psycopg.connect(url) as connection:
        connection.execute(sql, values)


def _rows(url, table, schema="invoice_agent"):
    with psycopg.connect(url, row_factory=dict_row) as connection:
        return connection.execute(f"SELECT * FROM {schema}.{table}").fetchall()


def _approve(store, saved):
    return store.approve(saved.case_id, saved.proposal.proposal_id, "Ana")


def _edit(store, saved, amount=90_000, reason="Agreed by phone."):
    return store.edit(saved.case_id, saved.proposal.proposal_id, "Ana", amount, reason)


def _reject(store, saved, reason="Not ours."):
    return store.reject(saved.case_id, saved.proposal.proposal_id, "Ana", reason)


def _decide(store, saved, action, amount=None, reason=""):
    """Save the decision, and post nothing yet."""
    return store.decide(
        saved.case_id, saved.proposal.proposal_id, "Ana", action, amount=amount, reason=reason
    )


def _only_approve(store, saved):
    return _decide(store, saved, "approved")


def _only_edit(store, saved, amount=90_000, reason="Agreed by phone."):
    return _decide(store, saved, "edited", amount, reason)


def _only_reject(store, saved, reason="Not ours."):
    return _decide(store, saved, "rejected", reason=reason)


def _post(store, saved):
    return store.post_approved(saved.case_id, saved.proposal.proposal_id)


APPROVING = pytest.mark.parametrize("approve", [_approve, _only_approve])
EDITING = pytest.mark.parametrize("edit", [_edit, _only_edit])
ACTIONS = pytest.mark.parametrize(
    "act", [_approve, _edit, _reject, _only_approve, _only_edit, _only_reject]
)
PAYING = pytest.mark.parametrize("act", [_approve, _edit, _only_approve, _only_edit])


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
    saved = save_case(store)
    assert (saved.case_id, saved.status) == ("case-001", "waiting")
    assert (saved.records, saved.pdf) == (make_records(), PDF)
    assert saved.proposal.result == make_result() and saved.proposal.records == make_records()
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
    saved = save_case(store)
    again = CaseStore(database_url)
    again.create_tables()
    assert again.load("case-001") == saved


def test_a_case_without_an_amount_is_saved(store):
    saved = save_case(
        store, status="needs_person", settlement=None, invoice=None, exception_type=None
    )
    assert saved.proposal.result.settlement is None and saved.log[0].details["payable"] is None


def test_summaries_show_the_latest_result_in_order(store, database_url):
    assert store.summaries() == []
    save_case(store, "case-002", number="INV-8")
    save_case(store)
    change_records(database_url, make_records(quantity=11))
    save_case(store, records=make_records(quantity=11), payable=5)
    found = [(s.case_id, s.status, s.result.settlement.payable) for s in store.summaries()]
    assert found == [("case-001", "waiting", 5), ("case-002", "waiting", 100_800)]


def test_a_summary_notices_changed_records(store, database_url):
    save_case(store)
    assert not store.summaries()[0].needs_processing
    change_records(database_url, make_records(quantity=11))
    assert store.summaries()[0].needs_processing
    assert store.summaries()[0].status == "waiting"


@pytest.mark.parametrize("act, amount", [(_approve, 100_800), (_edit, 90_000), (_reject, None)])
def test_a_summary_has_the_decided_amount(store, act, amount):
    act(store, save_case(store))
    summary = store.summaries()[0]
    assert summary.amount == amount and not summary.needs_processing


def test_a_case_and_the_list_agree(store):
    saved = save_case(store)
    assert store.summaries() == [saved.summary]
    _edit(store, saved)
    assert store.summaries() == [store.load("case-001").summary]


def test_a_case_is_saved_once(store):
    save_case(store)
    with pytest.raises(CaseError, match="already saved"):
        save_case(store)
    assert len(store.load("case-001").log) == 1


def test_records_that_changed_while_processing_are_noticed(store, database_url):
    save_case(store)
    change_records(database_url, make_records(quantity=11))
    with pytest.raises(CaseError, match="changed while"):
        save_case(store)
    assert len(store.load("case-001").log) == 1


def test_changed_records_need_processing(store, database_url):
    old = save_case(store)
    change_records(database_url, make_records(quantity=11))
    changed = store.load("case-001")
    assert changed.needs_processing and changed.proposal == old.proposal
    new = save_case(store, records=make_records(quantity=11))
    assert not new.needs_processing and new.status == "waiting"
    assert new.proposal.proposal_id > old.proposal.proposal_id


def test_an_outdated_case_waits_again_after_processing(store, database_url):
    save_case(store)
    _execute(database_url, "UPDATE invoice_agent.cases SET status = 'outdated'")
    assert store.load("case-001").needs_processing
    assert save_case(store).status == "waiting"


@pytest.mark.parametrize("status", ["approved", "posted", "closed", "rejected"])
def test_a_decided_case_is_never_processed_again(store, database_url, status):
    save_case(store)
    _execute(database_url, "UPDATE invoice_agent.cases SET status = %s", (status,))
    change_records(database_url, make_records(quantity=11))
    assert not store.load("case-001").needs_processing
    with pytest.raises(CaseError, match="already saved"):
        save_case(store, records=make_records(quantity=11))
    assert store.load("case-001").status == status


def test_a_nul_in_the_reason_is_kept(store):
    assert save_case(store, reason="a\0b").proposal.result.reason == "a\0b"


def test_two_schemas_do_not_see_each_other(database_url):
    first, second = (CaseStore(database_url, schema=name) for name in ("copy_a", "copy_b"))
    for store in (first, second):
        store.create_tables()
        save_case(store)
    assert _approve(first, first.load("case-001")) == "posted"
    assert second.load("case-001").status == "waiting"
    # The same invoice, but not a duplicate, because the other posting is in another schema.
    assert _approve(second, second.load("case-001")) == "posted"


def test_a_schema_name_is_quoted(database_url):
    store = CaseStore(database_url, schema='odd"; DROP TABLE x; --')
    store.create_tables()
    assert store.summaries() == []
    save_case(store)
    assert _approve(store, store.load("case-001")) == "posted"
    assert store.clear() == 1


@pytest.mark.parametrize("table", ["proposals", "decisions", "invoice_claims", "postings", "log"])
@pytest.mark.parametrize(
    "sql", ["UPDATE {} SET case_id = case_id", "DELETE FROM {}", "TRUNCATE {} CASCADE"]
)
@pytest.mark.parametrize("schema", ["invoice_agent", "copy_a"])
def test_the_database_refuses_changes(database_url, table, sql, schema):
    store = CaseStore(database_url, schema=schema)
    store.create_tables()
    _approve(store, save_case(store))
    before = _rows(database_url, table, schema)
    with pytest.raises(psycopg.errors.RaiseException, match="cannot be changed"):
        _execute(database_url, sql.format(f"{schema}.{table}"))
    assert before and _rows(database_url, table, schema) == before


def _build_index(url):
    index = ClauseIndex(url, FakeEmbedder(), FakeReranker())
    return index.build({"case-001": make_records().contract})


def test_building_the_search_index_keeps_cases(store, database_url):
    saved = save_case(store)
    _build_index(database_url)
    assert store.load("case-001") == saved


def test_clearing_removes_cases_and_keeps_the_search_index(store, database_url):
    _build_index(database_url)
    save_case(store)
    assert store.clear() == 1
    assert len(_rows(database_url, "clauses")) == 2
    left = "SELECT relname FROM pg_class WHERE relnamespace = 'invoice_agent'::regnamespace"
    with psycopg.connect(database_url) as connection:
        names = {name for (name,) in connection.execute(f"{left} AND relkind = 'r'")}
    assert names == {"clauses"}
    store.create_tables()
    assert store.summaries() == []


def test_reading_before_anything_is_saved_is_explained(database_url):
    with pytest.raises(NotSaved, match="invoice-agent process"):
        CaseStore(database_url).summaries()


def test_a_database_that_is_off_is_explained():
    with pytest.raises(CaseError, match="docker compose up -d"):
        CaseStore(OFF).create_tables()


def test_kinds_of_errors(store):
    with pytest.raises(NotSaved):
        store.load("case-999")
    with pytest.raises(DatabaseProblem):
        CaseStore(OFF).summaries()


def test_an_unknown_case(store):
    assert store.find("case-999") is None
    with pytest.raises(CaseError, match="case-999"):
        store.load("case-999")


def test_approving_posts_the_proposed_amount(store, database_url):
    saved = save_case(store)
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
    assert _approve(store, save_case(store, payable=0)) == "closed"
    assert _rows(database_url, "postings") == []
    after = store.load("case-001")
    assert after.status == "closed"
    assert [e.event for e in after.log] == ["proposed", "approved", "closed"]


def test_editing_posts_the_new_amount(store, database_url):
    assert _edit(store, save_case(store)) == "posted"
    (decision,), (posting,) = _rows(database_url, "decisions"), _rows(database_url, "postings")
    assert (decision["action"], decision["reason"]) == ("edited", "Agreed by phone.")
    assert decision["amount"] == posting["amount"] == 90_000


def test_editing_gives_an_amount_to_a_case_without_one(store, database_url):
    saved = save_case(store, status="needs_person", settlement=None)
    assert _edit(store, saved) == "posted"
    assert _rows(database_url, "postings")[0]["amount"] == 90_000


def test_rejecting_posts_nothing(store, database_url):
    assert _reject(store, save_case(store)) == "rejected"
    (decision,) = _rows(database_url, "decisions")
    assert (decision["action"], decision["amount"]) == ("rejected", None)
    assert _rows(database_url, "postings") == []
    after = store.load("case-001")
    assert after.status == "rejected"
    assert [e.event for e in after.log] == ["proposed", "rejected"]


@EDITING
@pytest.mark.parametrize("amount", [-1, 112_001])
def test_an_edited_amount_stays_within_the_billed_total(store, database_url, amount, edit):
    saved = save_case(store)
    with pytest.raises(CaseError, match="billed total"):
        edit(store, saved, amount)
    _assert_undecided(store, database_url)


@pytest.mark.parametrize(("amount", "status"), [(0, "closed"), (112_000, "posted")])
def test_the_limits_of_an_edited_amount_are_accepted(store, amount, status):
    assert _edit(store, save_case(store), amount) == status


@APPROVING
def test_a_proposal_above_the_billed_total_cannot_be_approved(store, database_url, approve):
    saved = save_case(store, payable=112_001)
    with pytest.raises(CaseError, match="billed total"):
        approve(store, saved)
    _assert_undecided(store, database_url)


@APPROVING
def test_a_case_without_an_amount_cannot_be_approved(store, database_url, approve):
    saved = save_case(store, status="needs_person", settlement=None)
    with pytest.raises(CaseError, match="no proposed amount"):
        approve(store, saved)
    _assert_undecided(store, database_url)


def test_an_unreadable_invoice_can_only_be_rejected(store, database_url):
    saved = save_case(store, status="needs_person", settlement=None, invoice=None)
    for act in (_approve, _edit, _only_approve, _only_edit):
        with pytest.raises(CaseError, match="can only be rejected"):
            act(store, saved)
    _assert_undecided(store, database_url)
    assert _reject(store, saved) == "rejected"


@pytest.mark.parametrize(("edit", "reject"), [(_edit, _reject), (_only_edit, _only_reject)])
@pytest.mark.parametrize("reason", ["", " \0 "])
def test_editing_and_rejecting_need_a_reason(store, database_url, reason, edit, reject):
    saved = save_case(store)
    with pytest.raises(CaseError, match="Give a reason"):
        edit(store, saved, reason=reason)
    with pytest.raises(CaseError, match="Give a reason"):
        reject(store, saved, reason)
    _assert_undecided(store, database_url)


def test_text_the_database_cannot_hold_is_replaced(store, database_url):
    saved = save_case(store)
    store.reject("case-001", saved.proposal.proposal_id, "A\0na", "Not\0ours \ud800")
    (decision,) = _rows(database_url, "decisions")
    assert (decision["reviewer"], decision["reason"]) == ("A na", "Not ours ?")


def test_a_blank_reviewer_is_refused(store, database_url):
    saved = save_case(store)
    with pytest.raises(CaseError, match="reviewer"):
        store.approve("case-001", saved.proposal.proposal_id, " \0")
    with pytest.raises(CaseError, match="reviewer"):
        store.decide("case-001", saved.proposal.proposal_id, " \0", "approved")
    _assert_undecided(store, database_url)


@ACTIONS
@pytest.mark.parametrize(
    ("first", "status"),
    [
        (_approve, "posted"),
        (lambda store, saved: _edit(store, saved, 0), "closed"),
        (_reject, "rejected"),
        (_only_approve, "approved"),
    ],
)
def test_a_decided_case_cannot_be_decided_again(store, database_url, first, status, act):
    saved = save_case(store)
    assert first(store, saved) == status
    before = store.load("case-001"), _rows(database_url, "postings")
    with pytest.raises(CaseError, match=f"is already {status}"):
        act(store, saved)
    assert (store.load("case-001"), _rows(database_url, "postings")) == before


@ACTIONS
def test_an_older_proposal_cannot_be_decided(store, database_url, act):
    old = save_case(store)
    change_records(database_url, make_records(quantity=11))
    save_case(store, records=make_records(quantity=11))
    with pytest.raises(CaseError, match="newer proposal"):
        act(store, old)
    _assert_undecided(store, database_url)


def test_a_proposal_of_another_case_cannot_be_decided(store, database_url):
    save_case(store)
    other = save_case(store, "case-002", number="INV-8")
    with pytest.raises(CaseError, match="case-001 has no proposal"):
        store.approve("case-001", other.proposal.proposal_id, "Ana")
    _assert_undecided(store, database_url)


def test_an_unknown_case_cannot_be_decided(store):
    with pytest.raises(CaseError, match="case-999"):
        store.approve("case-999", 1, "Ana")


@PAYING
def test_changed_records_stop_the_approval(store, database_url, act):
    saved = save_case(store)
    change_records(database_url, make_records(quantity=11))
    assert act(store, saved) == "outdated"
    assert _rows(database_url, "decisions") == _rows(database_url, "postings") == []
    after = store.load("case-001")
    assert after.status == "outdated"
    assert (after.log[-1].event, after.log[-1].reviewer) == ("outdated", "Ana")
    with pytest.raises(CaseError, match="invoice-agent process"):
        act(store, saved)


def test_changed_records_do_not_stop_a_rejection(store, database_url):
    saved = save_case(store)
    change_records(database_url, make_records(quantity=11))
    assert _reject(store, saved) == "rejected"


@PAYING
def test_an_invoice_is_posted_once(store, database_url, act):
    _approve(store, save_case(store))
    again = save_case(store, "case-002", number="inv-7")
    with pytest.raises(CaseError, match="already been posted"):
        act(store, again)
    _assert_undecided(store, database_url, "case-002")
    assert len(store.load("case-002").log) == 1


def test_two_suppliers_can_use_the_same_number(store):
    assert _approve(store, save_case(store)) == "posted"
    assert _approve(store, save_case(store, "case-002", supplier_id="SUP-02")) == "posted"


@PAYING
def test_an_earlier_invoice_with_the_same_number_stops_a_payment(store, database_url, act):
    saved = save_case(store, records=make_records(prior=[make_invoice("inv-7")]))
    with pytest.raises(CaseError, match="earlier invoice"):
        act(store, saved)
    _assert_undecided(store, database_url)
    assert _edit(store, saved, 0) == "closed"


def test_other_earlier_invoices_do_not_stop_a_payment(store):
    prior = [make_invoice("INV-6"), make_invoice("INV-7", supplier_id="SUP-02")]
    assert _approve(store, save_case(store, records=make_records(prior=prior))) == "posted"


def test_two_approvals_at_once_give_one_posting(store, database_url):
    saved = save_case(store)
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
    saved = save_case(store)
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
    save_case(store)
    _post_directly(database_url, 100_800)


def test_the_database_refuses_another_amount(store, database_url):
    _edit(store, save_case(store), 0)
    _post_directly(database_url, 5)


def test_the_database_refuses_a_posting_for_a_rejected_case(store, database_url):
    _reject(store, save_case(store))
    _post_directly(database_url, 100_800)


def test_the_database_refuses_an_amount_on_a_rejection(store, database_url):
    proposal_id = save_case(store).proposal.proposal_id
    sql = (
        "INSERT INTO invoice_agent.decisions "
        "(case_id, proposal_id, action, amount, reason, reviewer) "
        "VALUES ('case-001', %s, 'rejected', 5, 'Not ours.', 'Ana')"
    )
    with pytest.raises(psycopg.errors.CheckViolation):
        _execute(database_url, sql, (proposal_id,))


def test_creating_tables_that_exist_does_not_wait_for_a_decision(store, database_url):
    save_case(store)
    with psycopg.connect(database_url) as other:
        other.execute("LOCK TABLE invoice_agent.decisions, invoice_agent.log IN ROW EXCLUSIVE MODE")
        CaseStore(f"{database_url} options='-c lock_timeout=500'").create_tables()


OLD = ("cases", "proposals", "decisions", "postings", "log")


@pytest.fixture
def old_store(database_url):
    save_old_cases(database_url)
    return CaseStore(database_url)


@pytest.mark.parametrize("method", ["create_tables", "upgrade_tables"])
def test_old_tables_are_upgraded_and_keep_every_row(old_store, database_url, method):
    before = {table: _rows(database_url, table) for table in OLD}
    getattr(old_store, method)()
    getattr(old_store, method)()
    assert {table: _rows(database_url, table) for table in OLD} == before
    claim = {"case_id": "case-001", "supplier_id": "SUP-01", "invoice_number": "INV-1"}
    assert _rows(database_url, "invoice_claims") == [claim]
    with pytest.raises(psycopg.errors.RaiseException, match="cannot be changed"):
        _execute(database_url, "DELETE FROM invoice_agent.invoice_claims")
    _execute(database_url, "UPDATE invoice_agent.cases SET status = 'approved'")
    with pytest.raises(psycopg.errors.CheckViolation):
        _execute(database_url, "UPDATE invoice_agent.cases SET status = 'paid'")


def test_an_upgraded_case_can_be_decided(old_store):
    old_store.upgrade_tables()
    assert _approve(old_store, old_store.load("case-002")) == "posted"
    again = save_case(old_store, "case-003", number="inv-1")
    with pytest.raises(CaseError, match="already been posted"):
        _approve(old_store, again)


@pytest.mark.parametrize("upgraded", [True, False])
def test_an_older_program_cannot_post_without_a_claim(database_url, upgraded):
    """An older server can still run after the upgrade. It writes no claim."""
    store = CaseStore(database_url)
    if upgraded:
        save_old_cases(database_url)
    store.create_tables()
    saved = save_case(store, "case-003", number="INV-3")
    with pytest.raises(psycopg.errors.ForeignKeyViolation, match="postings_claim_fkey"):
        _execute(
            database_url,
            "INSERT INTO invoice_agent.decisions "
            "(case_id, proposal_id, action, amount, reason, reviewer) "
            f"VALUES ('case-003', {saved.proposal.proposal_id}, 'approved', 5000, '', 'Ana');"
            "INSERT INTO invoice_agent.postings (case_id, amount, supplier_id, invoice_number) "
            "VALUES ('case-003', 5000, 'SUP-01', 'INV-3')",
        )
    _assert_undecided(store, database_url, "case-003")
    assert _approve(store, saved) == "posted"


def test_upgrading_nothing_creates_nothing(database_url):
    CaseStore(database_url).upgrade_tables()
    with pytest.raises(NoTables, match="No cases are saved yet"):
        CaseStore(database_url).summaries()


def test_old_tables_without_an_upgrade_are_named_as_old(old_store, database_url):
    with pytest.raises(NoTables, match="older version"):
        _approve(old_store, old_store.load("case-002"))
    _assert_undecided(old_store, database_url, "case-002")


def test_old_tables_can_be_upgraded_by_several_programs_at_once(old_store, database_url):
    with ThreadPoolExecutor(4) as pool:
        for upgraded in [pool.submit(old_store.create_tables) for _ in range(4)]:
            upgraded.result()
    assert len(_rows(database_url, "invoice_claims")) == 1


def test_upgraded_tables_do_not_wait_for_a_decision(old_store, database_url):
    old_store.upgrade_tables()
    with psycopg.connect(database_url) as other:
        other.execute("LOCK TABLE invoice_agent.decisions, invoice_agent.log IN ROW EXCLUSIVE MODE")
        CaseStore(f"{database_url} options='-c lock_timeout=500'").create_tables()


def test_tables_can_be_created_by_several_programs_at_once(database_url):
    with ThreadPoolExecutor(8) as pool:
        for created in [pool.submit(CaseStore(database_url).create_tables) for _ in range(8)]:
            created.result()
    assert CaseStore(database_url).summaries() == []


def test_changing_an_order(store):
    save_case(store)
    change = OrderChange(order_number="PO-1", sku="SKU-1", before=10, after=11)
    assert store.change_order("case-001") == change
    saved = store.load("case-001")
    assert saved.records == make_records(quantity=11) and saved.proposal.records == make_records()
    assert saved.status == "waiting" and saved.needs_processing
    assert (saved.log[-1].event, saved.log[-1].details) == ("order_changed", change.model_dump())
    assert _approve(store, saved) == "outdated"


def test_the_order_that_the_invoice_names_is_changed(store):
    first, *_ = make_records().orders
    named = first.model_copy(update={"number": "PO-2"})
    records = make_records().model_copy(update={"orders": (first, named)})
    invoice = make_invoice().model_copy(update={"order_number": "PO-2"})
    save_case(store, records=records, invoice=invoice)
    assert store.change_order("case-001").order_number == "PO-2"
    assert store.load("case-001").records.orders[0] == first


@pytest.mark.parametrize(
    "invoice", [None, make_invoice().model_copy(update={"order_number": "PO-9"})]
)
def test_the_first_order_is_changed_if_none_is_named(store, invoice):
    save_case(store, status="needs_person", settlement=None, invoice=invoice)
    assert store.change_order("case-001").order_number == "PO-1"


def test_a_case_without_orders_has_none_to_change(store):
    save_case(store, records=make_records().model_copy(update={"orders": ()}))
    with pytest.raises(CaseError, match="no order"):
        store.change_order("case-001")


@ACTIONS
def test_a_decided_case_keeps_its_order(store, act):
    saved = save_case(store)
    status = act(store, saved)
    with pytest.raises(CaseError, match=f"is already {status}"):
        store.change_order("case-001")
    assert store.load("case-001").records == make_records()


def test_steps_are_saved(store):
    # A model can write a NUL, which PostgreSQL text cannot hold.
    step = ToolStep(name="search_contract", arguments={"query": "fuel\0surcharge"}, output="[]")
    save_case(store, steps=(step,))
    assert store.load("case-001").proposal.result.steps == (step,)


def test_a_decision_alone_posts_nothing(store, database_url):
    assert _only_edit(store, save_case(store), 5_000) == "approved"
    after = store.load("case-001")
    assert (after.status, after.summary.amount) == ("approved", 5_000)
    assert store.summaries() == [after.summary] and not after.needs_processing
    assert [entry.event for entry in after.log] == ["proposed", "edited"]
    assert _rows(database_url, "postings") == []


def test_approving_alone_keeps_the_proposed_amount(store):
    assert _only_approve(store, save_case(store)) == "approved"
    assert store.load("case-001").summary.amount == 100_800


@pytest.mark.parametrize(
    ("decide", "status"),
    [
        (lambda store, saved: _only_edit(store, saved, 0), "closed"),
        (_only_reject, "rejected"),
        (lambda store, saved: _edit(store, saved, 0), "closed"),
        (_reject, "rejected"),
    ],
)
def test_a_decision_without_an_amount_to_post_is_final(store, database_url, decide, status):
    saved = save_case(store)
    assert decide(store, saved) == status
    assert _rows(database_url, "invoice_claims") == []
    with pytest.raises(CaseError, match=f"case-001 is {status}, so nothing was posted"):
        _post(store, saved)


@pytest.mark.parametrize(("action", "amount"), [("edited", None), ("approved", 5), ("rejected", 5)])
def test_only_an_edit_has_an_amount(store, database_url, action, amount):
    saved = save_case(store)
    with pytest.raises(CaseError, match="amount"):
        _decide(store, saved, action, amount, "Agreed by phone.")
    _assert_undecided(store, database_url)


@pytest.mark.parametrize("act", [_approve, _edit, _only_approve, _only_edit])
@pytest.mark.parametrize(("first", "word"), [(_approve, "posted"), (_only_approve, "approved")])
def test_one_invoice_number_is_allowed_once(store, database_url, first, word, act):
    first(store, save_case(store))
    again = save_case(store, "case-002", number=" inv-7\0")
    with pytest.raises(CaseError, match=f"already been {word} for another case"):
        act(store, again)
    _assert_undecided(store, database_url, "case-002")
    assert _edit(store, again, 0) == "closed"


def _at_once(*calls):
    """Run each call in a thread, and return the results and the refusals."""
    barrier = Barrier(len(calls))

    def run(call):
        barrier.wait()
        try:
            return call()
        except CaseError as error:
            return error

    with ThreadPoolExecutor(len(calls)) as pool:
        found = list(pool.map(run, calls))
    refused = [x for x in found if isinstance(x, CaseError)]
    return [x for x in found if x not in refused], refused


def test_two_paths_at_once_allow_one_invoice(store, database_url):
    first, second = save_case(store), save_case(store, "case-002", number="inv-7")
    done, refused = _at_once(lambda: _approve(store, first), lambda: _only_approve(store, second))
    assert len(done) == len(refused) == 1 and "for another case" in str(refused[0])
    assert len(_rows(database_url, "invoice_claims")) == len(_rows(database_url, "decisions")) == 1


def test_an_approved_amount_is_posted_once(store, database_url):
    saved = save_case(store)
    _only_edit(store, saved, 5_000)
    posting = Posting(case_id="case-001", amount=5_000, already_posted=False)
    assert _post(store, saved) == posting
    after = store.load("case-001")
    assert _post(store, saved) == posting.model_copy(update={"already_posted": True})
    assert store.load("case-001") == after and after.status == "posted"
    (row,) = _rows(database_url, "postings")
    assert (row["amount"], row["supplier_id"], row["invoice_number"]) == (5_000, "SUP-01", "INV-7")
    assert [(entry.event, entry.reviewer) for entry in after.log[1:]] == [
        ("edited", "Ana"),
        ("posted", "Ana"),
    ]
    assert after.log[-1].details == {"amount": 5_000, "invoice_number": "INV-7"}


def test_a_case_posted_in_one_step_is_not_posted_again(store, database_url):
    saved = save_case(store)
    _approve(store, saved)
    assert _post(store, saved).already_posted
    assert len(_rows(database_url, "postings")) == 1


def test_two_postings_at_once_give_one(store, database_url):
    saved = save_case(store)
    _only_approve(store, saved)
    done, refused = _at_once(*[lambda: _post(store, saved)] * 2)
    assert refused == [] and sorted(x.already_posted for x in done) == [False, True]
    assert len(_rows(database_url, "postings")) == 1
    assert [entry.event for entry in store.load("case-001").log].count("posted") == 1


def test_a_case_without_a_decision_is_not_posted(store, database_url):
    saved = save_case(store)
    with pytest.raises(CaseError, match="case-001 is waiting, so nothing was posted"):
        _post(store, saved)
    change_records(database_url, make_records(quantity=11))
    assert _only_approve(store, saved) == "outdated"
    with pytest.raises(CaseError, match="case-001 is outdated, so nothing was posted"):
        _post(store, saved)
    assert _rows(database_url, "postings") == []


@pytest.mark.parametrize("decide", [_only_approve, _approve])
@pytest.mark.parametrize("step", [-1, 1])
def test_another_proposal_is_not_posted(store, decide, step):
    saved = save_case(store)
    decide(store, saved)
    before, number = store.load("case-001"), saved.proposal.proposal_id
    with pytest.raises(CaseError, match=f"is about proposal {number}, not {number + step}"):
        store.post_approved("case-001", number + step)
    assert store.load("case-001") == before


def test_an_unknown_case_is_not_posted(store):
    with pytest.raises(NotSaved, match="case-999"):
        store.post_approved("case-999", 1)


def test_saving_returns_the_number_of_the_proposal(store):
    assert store.count_proposals("case-001") == 0
    number = store.save_proposal(make_records(), PDF, make_result(), "prompt", "fake")
    assert number == store.load("case-001").proposal.proposal_id
    assert (store.count_proposals("case-001"), store.count_proposals("case-002")) == (1, 0)
