import subprocess
import sys

import pytest
from builders import OFF, PDF, change_records, make_records, save_case, save_old_cases
from fastapi.testclient import TestClient

from invoice_agent.cases import CaseError, CaseStore
from invoice_agent.server import create_app, main
from invoice_agent.views import case_row, case_view
from invoice_agent.workflow import CaseWorkflow


@pytest.fixture
def store(database_url):
    store = CaseStore(database_url)
    store.create_tables()
    return store


@pytest.fixture
def client(store):
    return _client(store)


def _client(store):
    return TestClient(create_app(store, "Ana"), base_url="http://127.0.0.1")


def _post(client, action, case_id="case-001", **body):
    return client.post(f"/api/cases/{case_id}/{action}", json=body)


def test_nothing_saved_yet(database_url):
    response = _client(CaseStore(database_url)).get("/api/cases")
    assert (response.status_code, response.json()) == (200, [])


def test_reading_a_case(client, store):
    saved = save_case(store)
    assert client.get("/api/cases").json() == [case_row(saved.summary).model_dump(mode="json")]
    assert client.get("/api/cases/case-001").json() == case_view(saved).model_dump(mode="json")
    pdf = client.get("/api/cases/case-001/invoice.pdf")
    assert (pdf.content, pdf.headers["content-type"]) == (PDF, "application/pdf")


def test_an_unknown_case(client):
    answers = [client.get(f"/api/cases/case-999{rest}") for rest in ("", "/invoice.pdf")]
    answers.append(_post(client, "approve", "case-999", proposal_id=1))
    for answer in answers:
        assert answer.status_code == 404
        assert answer.json()["detail"].startswith("case-999 is not saved.")


def test_approving(client, store):
    number = save_case(store).proposal.proposal_id
    response = _post(client, "approve", proposal_id=number)
    assert response.json() == {"status": "posted", "message": "case-001: posted PHP 1,008.00"}
    assert store.load("case-001").log[-1].reviewer == "Ana"
    again = _post(client, "approve", proposal_id=number)
    assert (again.status_code, again.json()) == (409, {"detail": "case-001 is already posted."})


def test_editing_reads_the_amount_as_a_person_writes_it(client, store):
    number = save_case(store).proposal.proposal_id
    response = _post(client, "edit", proposal_id=number, amount="1,000.50", reason="Agreed.")
    assert response.json()["message"] == "case-001: posted PHP 1,000.50"


@pytest.mark.parametrize("amount", ["", "1000.5", "-1", "ten"])
def test_an_amount_that_is_not_one(client, store, amount):
    number = save_case(store).proposal.proposal_id
    response = _post(client, "edit", proposal_id=number, amount=amount, reason="Agreed.")
    assert response.status_code == 422
    assert "Write it like 1,000.50." in response.json()["detail"]
    assert store.load("case-001").status == "waiting"


def test_rejecting(client, store):
    number = save_case(store).proposal.proposal_id
    refused = _post(client, "reject", proposal_id=number, reason=" ")
    assert (refused.status_code, refused.json()) == (409, {"detail": "Give a reason."})
    response = _post(client, "reject", proposal_id=number, reason="Not ours.")
    assert response.json() == {
        "status": "rejected",
        "message": "case-001: rejected, nothing was posted",
    }


def test_a_long_reason_is_accepted(client, store):
    number = save_case(store).proposal.proposal_id
    response = _post(client, "reject", proposal_id=number, reason="x" * 501)
    assert response.json()["status"] == "rejected"


def test_an_older_proposal_is_refused(client, store, database_url):
    number = save_case(store).proposal.proposal_id
    changed = make_records(quantity=11)
    change_records(database_url, changed)
    save_case(store, records=changed)
    response = _post(client, "approve", proposal_id=number)
    assert response.status_code == 409 and "newer proposal" in response.json()["detail"]


def test_changed_records_stop_an_approval(client, store, database_url):
    number = save_case(store).proposal.proposal_id
    change_records(database_url, make_records(quantity=11))
    response = _post(client, "approve", proposal_id=number)
    assert response.status_code == 200 and response.json()["status"] == "outdated"
    assert "invoice-agent process case-001" in response.json()["message"]


def test_a_restart_keeps_a_waiting_case(store, database_url):
    number = save_case(store).proposal.proposal_id
    restarted = _client(CaseStore(database_url))
    assert _post(restarted, "approve", proposal_id=number).json()["status"] == "posted"


def test_a_database_that_is_off():
    response = _client(CaseStore(OFF)).get("/api/cases")
    assert response.status_code == 503
    assert response.json()["detail"] == (
        "The database could not be used. Check that it runs with `docker compose up -d db`, "
        "then reload the page to see what was saved."
    )


def test_a_request_with_the_wrong_fields_is_refused_with_text(client, store):
    number = save_case(store).proposal.proposal_id
    for body in ({}, {"proposal_id": "x"}, {"proposal_id": number, "amount": "1"}):
        response = _post(client, "approve", **body)
        assert response.status_code == 422 and isinstance(response.json()["detail"], str)
    assert store.load("case-001").status == "waiting"


def test_other_websites_are_refused(client, store):
    number = save_case(store).proposal.proposal_id
    assert client.get("/api/cases", headers={"Host": "evil.example"}).status_code == 400
    plain = client.post(
        "/api/cases/case-001/approve",
        content=f'{{"proposal_id": {number}}}',
        headers={"Content-Type": "text/plain"},
    )
    assert plain.status_code == 422
    preflight = client.options(
        "/api/cases/case-001/approve",
        headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert "access-control-allow-origin" not in preflight.headers
    assert store.load("case-001").status == "waiting"


def test_the_server_has_no_model():
    code = (
        "import sys, invoice_agent.server; "
        "print([m for m in ('google.genai', 'fastembed', 'invoice_agent.gemini', "
        "'invoice_agent.local_models') if m in sys.modules])"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


def test_the_server_listens_on_this_computer_only(monkeypatch):
    calls = []
    monkeypatch.setattr("uvicorn.run", lambda app, **options: calls.append(options))
    main(["--port", "8123", "--database", OFF])
    assert (calls[0]["host"], calls[0]["port"]) == ("127.0.0.1", 8123)


@pytest.fixture
def started(monkeypatch):
    """Start the server as the command does, and return a client for its app."""
    apps = []
    monkeypatch.setattr("uvicorn.run", lambda app, **options: apps.append(app))

    def start(url, *options):
        main(["--database", url, *options])
        return TestClient(apps[-1], base_url="http://127.0.0.1")

    return start


def test_cases_from_the_version_before_can_be_decided(started, database_url):
    save_old_cases(database_url)
    response = _post(started(database_url), "approve", "case-002", proposal_id=2)
    assert (response.status_code, response.json()["status"]) == (200, "posted")


def test_the_server_starts_while_the_database_is_off(started):
    response = started(OFF).get("/api/cases")
    assert response.status_code == 503 and "docker compose up -d db" in response.json()["detail"]


def test_the_server_can_use_the_workflow(started, store, database_url, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    save_case(store)
    client = started(database_url, "--workflow")
    response = _post(client, "approve", proposal_id=1)
    assert (response.status_code, response.json()["status"]) == (200, "posted")
    with CaseWorkflow(database_url)._graph() as graph:
        state = graph.get_state({"configurable": {"thread_id": "case-001/1"}})
    assert state.values["proposal_id"] == 1 and state.next == ()


def test_an_approval_that_is_not_posted_yet_is_no_error(started, store, database_url, monkeypatch):
    def stop(self, state):
        raise CaseError("No connection.")

    monkeypatch.setattr(CaseWorkflow, "_post", stop)
    save_case(store)
    response = _post(started(database_url, "--workflow"), "approve", proposal_id=1)
    assert response.status_code == 200
    assert response.json() == {
        "status": "approved",
        "message": "Approved, but not posted yet. Run `invoice-agent resume`.",
    }


def test_the_workflow_needs_the_agents_packages(started, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "invoice_agent.workflow", None)
    with pytest.raises(SystemExit) as stopped:
        started(OFF, "--workflow")
    assert stopped.value.code == 2
    expected = '--workflow needs more packages. Run `pip install -e ".[agent]"` first.'
    assert expected in capsys.readouterr().err
