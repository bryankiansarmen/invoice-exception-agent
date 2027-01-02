import logging
import os
import subprocess
import sys

import psycopg
import pytest
from builders import OFF
from fastapi.testclient import TestClient

from invoice_agent.cases import CaseStore, DatabaseProblem
from invoice_agent.copies import Copies
from invoice_agent.demo_server import create_demo_app

HOST = "demo.example"
SECRET = "page-secret-for-tests-only-000000"
CRON_SECRET = "cron-secret-for-tests-only-000000"
CASE_ROUTES = (
    ("GET", "/api/cases"),
    ("GET", "/api/cases/case-047"),
    ("GET", "/api/cases/case-047/invoice.pdf"),
    ("POST", "/api/cases/case-047/approve"),
    ("POST", "/api/cases/case-047/edit"),
    ("POST", "/api/cases/case-047/reject"),
)
REFUSED = (403, {"detail": "This server only answers the demo's page."})
ENDED = (410, {"detail": "Your copy has ended. Press Start for a new one."})
BUSY = "The demo is busy: too many people are trying it. Try again later."


def _client(url, limit=200, **options):
    app = create_demo_app(Copies(url, limit), HOST, SECRET, CRON_SECRET)
    headers = {"X-Demo-Secret": SECRET}
    return TestClient(app, base_url=f"https://{HOST}", headers=headers, **options)


@pytest.fixture
def client(database_url):
    return _client(database_url)


def _start(client, replace=None):
    headers = {"X-Demo-Copy": replace} if replace else {}
    answer = client.post("/api/demo/copies", headers=headers)
    assert answer.status_code == 201 and list(answer.json()) == ["copy_id"]
    return {"X-Demo-Copy": answer.json()["copy_id"]}


def _view(client, copy, case_id="case-047"):
    return client.get(f"/api/cases/{case_id}", headers=copy).json()


def _post(client, copy, action, case_id="case-047", **body):
    body = {"proposal_id": _view(client, copy, case_id)["row"]["proposal_id"]} | body
    return client.post(f"/api/cases/{case_id}/{action}", json=body, headers=copy)


def _seen(answer):
    return answer.status_code, answer.json()


def test_a_visitor_decides_in_their_own_copy(client):
    one, two = _start(client), _start(client)
    assert len(client.get("/api/cases", headers=one).json()) == 8
    pdf = client.get("/api/cases/case-047/invoice.pdf", headers=one)
    assert pdf.content.startswith(b"%PDF")
    assert _post(client, one, "approve").json()["status"] == "posted"
    assert "by Demo visitor" in _view(client, one)["log"][-1]
    assert _view(client, two)["row"]["status"] == "waiting"


def test_a_proposal_number_does_not_reach_another_copy(client):
    one, two = _start(client), _start(client)
    # Decided in one, so that its number can only mean the case in two.
    assert _post(client, one, "approve").status_code == 200
    number = _view(client, two)["row"]["proposal_id"]
    assert _post(client, one, "approve", proposal_id=number).status_code == 409
    assert _view(client, two)["row"]["status"] == "waiting"


@pytest.mark.parametrize(("method", "path"), (*CASE_ROUTES, ("POST", "/api/demo/copies")))
def test_only_the_page_is_answered(client, method, path):
    copy = _start(client)
    for headers in (
        {"X-Demo-Secret": ""},
        {"X-Demo-Secret": SECRET[:-1]},
        {"X-Demo-Secret": b"\xe9"},
        {"X-Demo-Secret": CRON_SECRET},
        {"Host": "evil.example"},
    ):
        assert _seen(client.request(method, path, headers=copy | headers)) == REFUSED
    del client.headers["X-Demo-Secret"]
    assert _seen(client.request(method, path, headers=copy)) == REFUSED


@pytest.mark.parametrize(("method", "path"), CASE_ROUTES)
def test_no_copy_or_an_ended_one(client, database_url, method, path):
    copy = _start(client)
    with psycopg.connect(database_url) as connection:
        connection.execute("UPDATE demo.copies SET created_at = now() - interval '24 hours'")
    for headers in ({}, {"X-Demo-Copy": "x' --"}, {"X-Demo-Copy": "ab" * 16}, copy):
        assert _seen(client.request(method, path, headers=headers)) == ENDED


@pytest.mark.parametrize(("method", "path"), CASE_ROUTES)
def test_a_copy_that_ends_during_a_request(client, database_url, monkeypatch, method, path):
    copy = _start(client)
    open_copy = Copies.open

    def open_then_end(self, copy_id):
        store = open_copy(self, copy_id)
        with psycopg.connect(database_url) as connection:
            connection.execute(f"DROP SCHEMA copy_{copy_id} CASCADE")
        return store

    monkeypatch.setattr(Copies, "open", open_then_end)
    body = {"proposal_id": 1, "amount": "1.00", "reason": "Agreed."}
    options = {} if method == "GET" else {"json": body}
    if path.endswith("reject"):
        body.pop("amount")
    if path.endswith("approve"):
        options = {"json": {"proposal_id": 1}}
    assert _seen(client.request(method, path, headers=copy, **options)) == ENDED


def test_the_demo_is_busy(database_url):
    client = _client(database_url, limit=1)
    old = _start(client)
    assert _seen(client.post("/api/demo/copies")) == (503, {"detail": BUSY})
    new = _start(client, replace=old["X-Demo-Copy"])
    assert client.get("/api/cases", headers=new).status_code == 200
    assert _seen(client.get("/api/cases", headers=old)) == ENDED


def test_the_daily_job_removes_expired_copies(client, database_url):
    path = "/api/demo/remove-expired"
    # The host's daily job can use another address, and does not know the page's secret.
    del client.headers["X-Demo-Secret"]
    job = {"Host": "other.example", "Authorization": f"Bearer {CRON_SECRET}"}
    assert _seen(client.get(path, headers=job)) == (200, {"removed": 0})
    _start(_client(database_url))
    with psycopg.connect(database_url) as connection:
        connection.execute("UPDATE demo.copies SET created_at = now() - interval '24 hours'")
    for headers in (
        {},
        {"X-Demo-Secret": SECRET},
        {"Authorization": f"Bearer {SECRET}"},
        {"Authorization": CRON_SECRET},
    ):
        assert client.get(path, headers=headers).status_code == 401
    assert _seen(client.get(path, headers=job)) == (200, {"removed": 1})


def test_a_long_reason_is_refused(client):
    copy = _start(client)
    long = _post(client, copy, "reject", reason="x" * 501)
    assert _seen(long) == (422, {"detail": "Write a reason of 500 characters or fewer."})
    long = _post(client, copy, "edit", amount="1.00", reason="x" * 501)
    assert long.status_code == 422
    assert _post(client, copy, "reject", reason="x" * 500).json()["status"] == "rejected"


def test_two_cases_have_a_note(client):
    copy = _start(client)
    ids = [row["case_id"] for row in client.get("/api/cases", headers=copy).json()]
    notes = {case_id: _view(client, copy, case_id)["note"] for case_id in ids}
    assert notes.pop("case-001").startswith("The search agent handled this case.")
    assert notes.pop("attack-20").startswith("This case is an attack that we wrote.")
    assert set(notes.values()) == {None}


def test_an_unknown_case(client):
    answer = client.get("/api/cases/case-999", headers=_start(client))
    # Not the command that the normal server names, because a visitor cannot run it.
    assert _seen(answer) == (404, {"detail": "There is no such case."})


def test_the_database_is_off():
    client = _client(OFF)
    message = {"detail": "The demo is not available right now. Try again in a minute."}
    for method, path in (("POST", "/api/demo/copies"), ("GET", "/api/cases")):
        answer = client.request(method, path, headers={"X-Demo-Copy": "ab" * 16})
        assert _seen(answer) == (503, message)


def test_a_copys_id_is_not_logged(client, monkeypatch, caplog):
    copy = _start(client)
    copy_id = copy["X-Demo-Copy"]

    def fail(store):
        raise DatabaseProblem(f'permission denied for schema "copy_{copy_id}"')

    monkeypatch.setattr(CaseStore, "summaries", fail)
    # Another test can have started uvicorn's own logging, which keeps this to itself.
    monkeypatch.setattr(logging.getLogger("uvicorn.error"), "propagate", True)
    assert client.get("/api/cases", headers=copy).status_code == 503
    assert "permission denied" in caplog.text and copy_id not in caplog.text


def test_there_is_no_documentation_page(client):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


SETTINGS = {
    "DATABASE_URL": OFF,
    "DEMO_HOST": HOST,
    "DEMO_SECRET": SECRET,
    "CRON_SECRET": CRON_SECRET,
}


def _load(changes):
    values = {name: value for name, value in os.environ.items() if name not in SETTINGS}
    values |= {name: value for name, value in (SETTINGS | changes).items() if value is not None}
    command = [sys.executable, "-c", "from invoice_agent.demo_app import app; print(app.title)"]
    return subprocess.run(command, capture_output=True, text=True, env=values)


def test_the_demo_starts_with_its_settings():
    assert _load({}).stdout.strip() == "Invoice review demo"


@pytest.mark.parametrize(
    ("changes", "named"),
    [
        ({"DATABASE_URL": None}, "DATABASE_URL"),
        ({"DEMO_HOST": ""}, "DEMO_HOST"),
        ({"DEMO_SECRET": None}, "DEMO_SECRET"),
        ({"CRON_SECRET": " "}, "CRON_SECRET"),
        ({"DEMO_SECRET": SECRET[:31]}, "DEMO_SECRET"),
        ({"CRON_SECRET": CRON_SECRET[:31]}, "CRON_SECRET"),
        ({"CRON_SECRET": SECRET}, "CRON_SECRET"),
    ],
)
def test_the_demo_refuses_to_start(changes, named):
    done = _load(changes)
    assert done.returncode != 0
    message = done.stderr.strip().splitlines()[-1]
    assert named in message
    for value in (OFF, SECRET[:31], CRON_SECRET[:31]):
        assert value not in done.stderr


@pytest.mark.parametrize(
    "url", ["'postgresql://u:HUNTER2@h.example/db'", "postgresql://u:HUN%TER2@h.example/db"]
)
def test_a_mistyped_database_address_is_not_shown(url):
    done = _load({"DATABASE_URL": url})
    assert done.returncode != 0
    assert "DATABASE_URL" in done.stderr.strip().splitlines()[-1]
    assert "HUN" not in done.stderr


def test_a_copy_from_the_version_before_has_ended(client, database_url):
    copy = _start(client)
    with psycopg.connect(database_url) as connection:
        connection.execute(f"DROP TABLE copy_{copy['X-Demo-Copy']}.invoice_claims CASCADE")
    assert _seen(_post(client, copy, "approve")) == ENDED
    assert _view(client, copy)["row"]["status"] == "waiting"
