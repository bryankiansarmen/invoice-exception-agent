import json
from contextlib import contextmanager
from dataclasses import replace

import psycopg
import pytest
from builders import OFF, change_records
from fakes import FakeModel, call, printed, says, word_search
from langgraph.checkpoint.postgres import PostgresSaver

from invoice_agent import workflow as workflow_module
from invoice_agent.cases import CaseError, CaseStore, DatabaseProblem
from invoice_agent.generator import generate
from invoice_agent.llm import ModelError
from invoice_agent.pdf import render_invoice
from invoice_agent.run import CaseFiles, run_case
from invoice_agent.workflow import CaseWorkflow

CASE = next(case for case, answer in generate(7) if answer.variant == "no_clause")
PDF = render_invoice(CASE.invoice, CASE.layout)
READ = says(printed(CASE.invoice))
FOUND = call("submit_finding", clause_id=None, reason="None fits.")
BUSY = ModelError("The model is busy.")


@pytest.fixture
def workflow(database_url):
    workflow = CaseWorkflow(database_url)
    workflow.create_tables()
    return workflow


def _files(*replies, records=CASE.records):
    return CaseFiles(records, PDF, FakeModel(replies))


def _propose(workflow, *replies, records=CASE.records, method="prompt"):
    """Return the result and how often a model was asked."""
    files = _files(*(replies or (READ, FOUND)), records=records)
    result = workflow.propose("case-001", files, method, "fake")
    return result, len(files.model.requests)


def _state(workflow, thread):
    with workflow._graph() as graph:
        return graph.get_state({"configurable": {"thread_id": thread}})


def _proposals(url):
    with psycopg.connect(url) as db:
        return db.execute("SELECT count(*) FROM invoice_agent.proposals").fetchone()[0]


def _forget_cases(url):
    """As after `clear-cases` of an older version, or a restored backup of the cases."""
    with psycopg.connect(url) as db:
        db.execute("DROP SCHEMA invoice_agent CASCADE")
    CaseStore(url).create_tables()


def _stop_after_saving(monkeypatch, workflow, saved_model="fake"):
    def save_and_stop(records, pdf, result, method, _):
        CaseStore.save_proposal(workflow, records, pdf, result, method, saved_model)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(workflow, "save_proposal", save_and_stop)
        with pytest.raises(KeyboardInterrupt):
            _propose(workflow)


def test_a_case_waits_after_its_proposal(workflow):
    result, _ = _propose(workflow)
    saved = workflow.load("case-001")
    assert saved.status == "waiting" and saved.proposal.result == result
    assert (saved.proposal.method, saved.proposal.model) == ("prompt", "fake")
    assert saved.pdf == PDF and result.status == "proposed"
    state = _state(workflow, "case-001/1")
    assert state.next == ("wait",)
    assert state.values["proposal_id"] == saved.proposal.proposal_id


def test_the_agent_works_in_the_workflow(workflow):
    search = call("search_contract", query="price")
    files = replace(_files(READ, search, FOUND), search=word_search(CASE.records))
    result = workflow.propose("case-001", files, "agent", "fake")
    assert result.status == "proposed" and len(result.steps) == 1


def test_a_stopped_case_does_not_read_the_invoice_again(workflow, database_url):
    with pytest.raises(ModelError, match="busy"):
        _propose(workflow, READ, BUSY)
    result, asked = _propose(workflow, FOUND)
    assert (result.status, result.model_calls, asked) == ("proposed", 2, 1)
    assert _proposals(database_url) == 1


@pytest.mark.parametrize("changed", ["method", "records", "version"])
def test_a_stopped_case_starts_again_if_something_changed(workflow, monkeypatch, changed):
    with pytest.raises(ModelError):
        _propose(workflow, READ, BUSY)
    options = {}
    if changed == "method":
        options = {"method": "agent"}
    elif changed == "records":
        contract = CASE.records.contract
        shorter = contract.model_copy(update={"clauses": contract.clauses[:-1]})
        options = {"records": CASE.records.model_copy(update={"contract": shorter})}
    else:
        monkeypatch.setattr(workflow_module, "GRAPH_VERSION", 2)
    result, asked = _propose(workflow, READ, FOUND, **options)
    assert (result.status, asked) == ("proposed", 2)


def test_a_stop_after_saving_leaves_one_proposal(workflow, database_url, monkeypatch):
    _stop_after_saving(monkeypatch, workflow)
    assert _state(workflow, "case-001/1").next == ("save",)
    workflow.catch_up("case-001")
    assert _proposals(database_url) == 1
    state = _state(workflow, "case-001/1")
    assert state.next == ("wait",)
    assert state.values["proposal_id"] == workflow.load("case-001").proposal.proposal_id


def test_catching_up_forgets_a_thread_about_another_proposal(workflow, database_url, monkeypatch):
    """Two programs processed the case, and the other one saved first."""
    _stop_after_saving(monkeypatch, workflow, saved_model="other")
    workflow.catch_up("case-001")
    assert _proposals(database_url) == 1
    assert _state(workflow, "case-001/1").values == {}


def test_catching_up_leaves_a_waiting_thread_alone(workflow):
    _propose(workflow)
    before = _state(workflow, "case-001/1")
    workflow.catch_up("case-001")
    assert _state(workflow, "case-001/1").config == before.config


@pytest.mark.parametrize("finished", [True, False])
def test_an_old_thread_of_a_forgotten_case_is_not_used(workflow, database_url, finished):
    _propose(workflow)
    if finished:
        with workflow._graph() as graph:
            config = {"configurable": {"thread_id": "case-001/1"}}
            graph.update_state(config, {}, as_node="post")
        assert _state(workflow, "case-001/1").next == ()
    _forget_cases(database_url)
    _, asked = _propose(workflow)
    assert asked == 2
    state = _state(workflow, "case-001/1")
    assert state.next == ("wait",)
    assert state.values["proposal_id"] == workflow.load("case-001").proposal.proposal_id


def test_a_changed_case_gets_a_second_thread(workflow):
    _propose(workflow)
    number = workflow.load("case-001").proposal.proposal_id
    workflow.change_order("case-001")
    assert workflow.decide("case-001", number, "Ana", "approved") == "outdated"
    _, asked = _propose(workflow, records=workflow.load("case-001").records)
    assert asked == 2 and workflow.count_proposals("case-001") == 2
    assert _state(workflow, "case-001/2").next == ("wait",)
    assert workflow.load("case-001").status == "waiting"


def test_an_outdated_case_gets_a_new_proposal_even_if_it_is_the_same(workflow, database_url):
    """The records changed and changed back, so only the status says that it is outdated."""
    _propose(workflow)
    number = workflow.load("case-001").proposal.proposal_id
    workflow.change_order("case-001")
    workflow.decide("case-001", number, "Ana", "approved")
    change_records(database_url, CASE.records)
    _propose(workflow)
    saved = workflow.load("case-001")
    assert saved.status == "waiting" and saved.proposal.proposal_id != number


def test_a_nul_character_can_be_saved(workflow):
    line = {**json.loads(printed(CASE.invoice))["lines"][0], "description": "Bolts\x00"}
    lines = [line, *json.loads(printed(CASE.invoice))["lines"][1:]]
    found = call("submit_finding", clause_id=None, reason="None\x00 fits.")
    result, _ = _propose(workflow, says(printed(CASE.invoice, lines=lines)), found)
    assert "\x00" in result.reason and "\x00" in result.invoice.lines[0].description
    assert workflow.load("case-001").proposal.result == result
    assert _state(workflow, "case-001/1").next == ("wait",)


def test_the_checkpoints_hold_neither_the_pdf_nor_the_records(workflow, database_url):
    _propose(workflow)
    with psycopg.connect(database_url) as db:
        rows = db.execute("SELECT checkpoint::text FROM workflow.checkpoints").fetchall()
        for table in ("checkpoint_blobs", "checkpoint_writes"):
            rows += db.execute(f"SELECT blob FROM workflow.{table}").fetchall()
    kept = b"".join(v.encode() if isinstance(v, str) else v or b"" for (v,) in rows)
    assert CASE.invoice.number.encode() in kept
    assert b"%PDF" not in kept and PDF[:40] not in kept
    for clause in CASE.records.contract.clauses:
        assert clause.text[:40].encode() not in kept


def test_the_state_is_plain_json(workflow):
    _propose(workflow)
    values = _state(workflow, "case-001/1").values
    assert json.loads(json.dumps(values)) == values


def test_a_problem_with_the_checkpoints_is_explained(workflow, monkeypatch):
    with pytest.raises(DatabaseProblem, match="docker compose up"):
        CaseWorkflow(OFF).catch_up("case-001")

    @contextmanager
    def broken(url):
        raise psycopg.OperationalError("gone")
        yield

    with monkeypatch.context() as patch:
        patch.setattr(workflow_module, "open_checkpoints", broken)
        for run in (lambda: _propose(workflow), lambda: workflow.catch_up("case-001")):
            with pytest.raises(DatabaseProblem, match="gone"):
                run()

    def cannot_write(*_, **__):
        raise psycopg.OperationalError("full")

    monkeypatch.setattr(PostgresSaver, "put", cannot_write)
    with pytest.raises(DatabaseProblem, match="full"):
        _propose(workflow)


def test_a_case_that_was_saved_by_another_program_is_refused(workflow):
    result = run_case("case-001", CASE.records, PDF, FakeModel([READ, FOUND]), None)
    workflow.save_proposal(CASE.records, PDF, result, "prompt", "other")
    with pytest.raises(CaseError, match="already saved"):
        _propose(workflow)
