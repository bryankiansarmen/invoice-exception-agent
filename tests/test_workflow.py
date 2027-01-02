import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import psycopg
import pytest
from builders import OFF, change_records
from fakes import FakeModel, call, printed, says, word_search
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.types import Command

from invoice_agent import checkpoints as checkpoints_module
from invoice_agent import workflow as workflow_module
from invoice_agent.cases import CaseError, CaseStore, DatabaseProblem
from invoice_agent.checkpoints import clear_checkpoints, one_at_a_time, open_checkpoints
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


@contextmanager
def _checkpoints_off(url):
    raise psycopg.OperationalError("gone")
    yield


@contextmanager
def _held(url, thread):
    """Another program moves the thread, and does not finish."""
    with open_checkpoints(url) as saver, one_at_a_time(saver.conn, thread):
        yield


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


def test_a_stopped_case_starts_again_if_its_steps_cannot_be_read(workflow, database_url):
    """The steps before the saving have checkpoints of their own, inside the thread."""
    with pytest.raises(ModelError):
        _propose(workflow, READ, BUSY)
    with psycopg.connect(database_url) as db:
        damage = "UPDATE workflow.checkpoints SET checkpoint = '{}' WHERE checkpoint_ns <> ''"
        assert db.execute(damage).rowcount > 0
    result, asked = _propose(workflow)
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


def test_catching_up_forgets_a_thread_of_another_version(workflow, monkeypatch):
    _stop_after_saving(monkeypatch, workflow)
    monkeypatch.setattr(workflow_module, "GRAPH_VERSION", 2)
    workflow.catch_up("case-001")
    assert _state(workflow, "case-001/1").values == {}
    number = workflow.load("case-001").proposal.proposal_id
    assert workflow.approve("case-001", number, "Ana") == "posted"


def test_catching_up_waits_for_a_program_that_moves_the_thread(workflow, database_url, monkeypatch):
    _stop_after_saving(monkeypatch, workflow)
    monkeypatch.setattr(checkpoints_module, "LOCK_WAIT", 0.1)
    with _held(database_url, "case-001/1"):
        with pytest.raises(DatabaseProblem, match="another program"):
            workflow.catch_up("case-001")
    workflow.catch_up("case-001")
    assert _state(workflow, "case-001/1").next == ("wait",)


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
    saved = workflow.load("case-001").proposal
    assert saved.result == result
    assert _state(workflow, "case-001/1").next == ("wait",)
    assert workflow.approve("case-001", saved.proposal_id, "Ana") == "posted"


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

    with monkeypatch.context() as patch:
        patch.setattr(workflow_module, "open_checkpoints", _checkpoints_off)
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


def _proposed(workflow):
    _propose(workflow)
    return workflow.load("case-001").proposal.proposal_id


def _approved(workflow):
    """Only the decision is saved, as if the program stopped after it."""
    number = _proposed(workflow)
    assert workflow.decide("case-001", number, "Ana", "approved") == "approved"
    return number


def _resume_directly(workflow, thread, number):
    with workflow._graph() as graph:
        config = {"configurable": {"thread_id": thread}}
        graph.invoke(Command(resume=number), config, durability="sync")


def _count_postings(url):
    with psycopg.connect(url) as db:
        return db.execute("SELECT count(*) FROM invoice_agent.postings").fetchone()[0]


def _events(workflow):
    return [entry.event for entry in workflow.load("case-001").log]


def test_an_approval_continues_the_thread(workflow, database_url):
    number = _proposed(workflow)
    before = _state(workflow, "case-001/1").values
    assert workflow.approve("case-001", number, "Ana") == "posted"
    state = _state(workflow, "case-001/1")
    assert state.next == () and state.values == before
    assert _count_postings(database_url) == 1
    assert _events(workflow) == ["proposed", "approved", "posted"]


def test_a_resume_without_a_decision_posts_nothing(workflow, database_url):
    number = _proposed(workflow)
    _resume_directly(workflow, "case-001/1", number)
    assert _state(workflow, "case-001/1").next == ("wait",)
    assert workflow.load("case-001").status == "waiting"
    assert _count_postings(database_url) == 0
    assert workflow.approve("case-001", number, "Ana") == "posted"


def _without_a_thread(workflow, monkeypatch, url):
    number = _proposed(workflow)
    clear_checkpoints(url)
    return number


def _saved_without_a_workflow(workflow, monkeypatch, url):
    result = run_case("case-001", CASE.records, PDF, FakeModel([READ, FOUND]), None)
    return CaseStore(url).save_proposal(CASE.records, PDF, result, "prompt", "fake")


def _with_a_thread_of_another_version(workflow, monkeypatch, url):
    number = _proposed(workflow)
    monkeypatch.setattr(workflow_module, "GRAPH_VERSION", 2)
    return number


def _with_a_thread_that_cannot_be_read(workflow, monkeypatch, url):
    number = _proposed(workflow)
    with psycopg.connect(url) as db:
        db.execute("UPDATE workflow.checkpoints SET checkpoint = '{}'")
    return number


@pytest.mark.parametrize(
    "prepare",
    [
        _without_a_thread,
        _saved_without_a_workflow,
        _with_a_thread_of_another_version,
        _with_a_thread_that_cannot_be_read,
    ],
)
def test_a_case_without_a_usable_thread_can_be_approved(
    workflow, monkeypatch, database_url, prepare
):
    number = prepare(workflow, monkeypatch, database_url)
    assert workflow.approve("case-001", number, "Ana") == "posted"
    assert _count_postings(database_url) == 1
    assert _state(workflow, "case-001/1").next == ()


def test_a_refused_decision_leaves_the_case_waiting(workflow):
    number = _proposed(workflow)
    with pytest.raises(CaseError, match="billed total"):
        workflow.edit("case-001", number, "Ana", CASE.invoice.total + 1, "More.")
    assert _state(workflow, "case-001/1").next == ("wait",)
    assert workflow.edit("case-001", number, "Ana", 5_000, "Agreed.") == "posted"
    assert workflow.load("case-001").summary.amount == 5_000


@pytest.mark.parametrize("status", ["closed", "rejected"])
def test_a_decision_without_a_posting_ends_the_thread(workflow, database_url, status):
    number = _proposed(workflow)
    if status == "closed":
        assert workflow.edit("case-001", number, "Ana", 0, "Nothing owed.") == "closed"
    else:
        assert workflow.reject("case-001", number, "Ana", "Not ours.") == "rejected"
    assert _state(workflow, "case-001/1").next == ()
    assert _count_postings(database_url) == 0


def test_an_outdated_approval_ends_the_thread(workflow):
    number = _proposed(workflow)
    workflow.change_order("case-001")
    assert workflow.approve("case-001", number, "Ana") == "outdated"
    assert _state(workflow, "case-001/1").next == ()


def test_an_approval_counts_if_the_checkpoints_cannot_be_opened(
    workflow, database_url, monkeypatch, caplog
):
    number = _proposed(workflow)
    with monkeypatch.context() as patch:
        patch.setattr(workflow_module, "open_checkpoints", _checkpoints_off)
        assert workflow.approve("case-001", number, "Ana") == "approved"
    assert "case-001" in caplog.text and "gone" in caplog.text
    assert _count_postings(database_url) == 0
    assert workflow.resume() == [("case-001", "posted")]
    assert _count_postings(database_url) == 1
    assert workflow.resume() == []


def test_an_approval_does_not_wait_forever_for_another_program(
    workflow, database_url, monkeypatch, caplog
):
    number = _proposed(workflow)
    monkeypatch.setattr(checkpoints_module, "LOCK_WAIT", 0.1)
    with _held(database_url, "case-001/1"):
        assert workflow.approve("case-001", number, "Ana") == "approved"
    assert "another program" in caplog.text
    assert "Run `invoice-agent resume`" in caplog.text and "same command" not in caplog.text
    assert workflow.resume() == [("case-001", "posted")]
    assert _count_postings(database_url) == 1


def test_a_posting_without_its_checkpoint_is_not_repeated(workflow, database_url, monkeypatch):
    number = _proposed(workflow)
    post = CaseWorkflow._post

    def post_and_stop(self, state):
        post(self, state)
        raise psycopg.OperationalError("gone")

    with monkeypatch.context() as patch:
        patch.setattr(CaseWorkflow, "_post", post_and_stop)
        assert workflow.approve("case-001", number, "Ana") == "posted"
    assert _state(workflow, "case-001/1").next == ("post",)
    assert workflow.resume() == [("case-001", "posted")]
    assert _state(workflow, "case-001/1").next == ()
    assert _count_postings(database_url) == 1
    assert _events(workflow).count("posted") == 1


@pytest.mark.parametrize("stopped_at", ["check_decision", "post"])
def test_resume_continues_at_the_step_that_stopped(workflow, monkeypatch, stopped_at):
    number = _proposed(workflow)

    def stop(self, state):
        raise psycopg.OperationalError("gone")

    with monkeypatch.context() as patch:
        patch.setattr(CaseWorkflow, f"_{stopped_at}", stop)
        assert workflow.approve("case-001", number, "Ana") == "approved"
    assert _state(workflow, "case-001/1").next == (stopped_at,)
    assert workflow.resume() == [("case-001", "posted")]


def test_resume_ends_an_old_posting_step_of_a_rejected_case(workflow, database_url, monkeypatch):
    """The cases were made again without the workflow, and the proposal got the same number."""
    number = _proposed(workflow)

    def stop(self, state):
        raise psycopg.OperationalError("gone")

    with monkeypatch.context() as patch:
        patch.setattr(CaseWorkflow, "_post", stop)
        assert workflow.approve("case-001", number, "Ana") == "approved"
    _forget_cases(database_url)
    assert _saved_without_a_workflow(workflow, monkeypatch, database_url) == number
    CaseStore(database_url).reject("case-001", number, "Ana", "Not ours.")
    assert _state(workflow, "case-001/1").next == ("post",)
    assert workflow.resume() == [("case-001", "rejected")]
    assert workflow.resume() == []
    assert _count_postings(database_url) == 0


def test_approved_cases_can_be_posted_after_the_schema_was_deleted(workflow, database_url):
    """As the README says, for checkpoint tables that are damaged."""
    _approved(workflow)
    with psycopg.connect(database_url) as db:
        db.execute("DROP TABLE workflow.checkpoint_blobs")
    assert workflow.resume() == [("case-001", "approved")]
    with psycopg.connect(database_url) as db:
        db.execute("DROP SCHEMA workflow CASCADE")
    assert workflow.resume() == [("case-001", "posted")]
    assert _count_postings(database_url) == 1


def test_resume_leaves_a_waiting_case_alone(workflow):
    _proposed(workflow)
    assert workflow.resume() == []
    assert _state(workflow, "case-001/1").next == ("wait",)


def test_resume_reports_a_case_that_is_still_not_posted(workflow, monkeypatch):
    _approved(workflow)

    def stop(self, state):
        raise psycopg.OperationalError("gone")

    monkeypatch.setattr(CaseWorkflow, "_post", stop)
    assert workflow.resume() == [("case-001", "approved")]


def test_resume_says_that_the_checkpoints_cannot_be_opened(workflow, monkeypatch):
    _approved(workflow)
    monkeypatch.setattr(workflow_module, "open_checkpoints", _checkpoints_off)
    with pytest.raises(DatabaseProblem, match="gone"):
        workflow.resume()


@pytest.mark.parametrize("has_thread", [True, False])
def test_many_can_resume_at_once(workflow, database_url, has_thread, caplog):
    _approved(workflow)
    if not has_thread:
        clear_checkpoints(database_url)
    with ThreadPoolExecutor(4) as pool:
        for moved in pool.map(lambda _: workflow.resume(), range(4)):
            assert moved in ([], [("case-001", "posted")])
    assert _count_postings(database_url) == 1
    assert _events(workflow).count("posted") == 1
    assert _state(workflow, "case-001/1").next == () and caplog.text == ""


def test_an_approval_and_a_resume_at_once_post_once(workflow, database_url, caplog):
    number = _proposed(workflow)
    with ThreadPoolExecutor(3) as pool:
        resumes = [pool.submit(workflow.resume) for _ in range(2)]
        assert pool.submit(workflow.approve, "case-001", number, "Ana").result() == "posted"
        for resume in resumes:
            resume.result()
    assert _count_postings(database_url) == 1
    assert _events(workflow).count("posted") == 1 and caplog.text == ""


def test_clearing_forgets_the_threads_too(workflow, database_url):
    _proposed(workflow)
    assert workflow.clear() == 1
    with psycopg.connect(database_url) as db:
        left = db.execute("SELECT count(*) FROM pg_tables WHERE tablename LIKE 'checkpoint%'")
        assert left.fetchone() == (0,)
    with pytest.raises(DatabaseProblem, match="docker compose up"):
        CaseWorkflow(OFF).clear()


def _program(url, step):
    command = [sys.executable, str(Path(__file__).with_name("workflow_process.py")), url, step]
    return subprocess.Popen(command, stdout=subprocess.PIPE, text=True)


def _run_until_ready_then_kill(url, stop):
    with _program(url, stop) as program:
        try:
            assert program.stdout.readline() == "READY\n"
        finally:
            program.kill()
        # It ends when the program is really gone. On Windows, `kill` can return before that.
        assert program.stdout.read() == ""


def _finish(url):
    with _program(url, "finish") as program:
        assert program.wait(60) == 0


@pytest.mark.parametrize(
    "stop, status, step",
    [
        ("after save", "waiting", "save"),
        ("waiting", "waiting", "wait"),
        ("after decision", "approved", "wait"),
        ("after posting", "posted", "post"),
    ],
)
def test_a_killed_program_leaves_one_posting(database_url, stop, status, step):
    _run_until_ready_then_kill(database_url, stop)
    workflow = CaseWorkflow(database_url)
    assert workflow.load("case-001").status == status
    assert _state(workflow, "case-001/1").next == (step,)
    _finish(database_url)
    assert workflow.load("case-001").status == "posted"
    assert _state(workflow, "case-001/1").next == ()
    assert _count_postings(database_url) == 1 and _proposals(database_url) == 1
    assert _events(workflow) == ["proposed", "approved", "posted"]
