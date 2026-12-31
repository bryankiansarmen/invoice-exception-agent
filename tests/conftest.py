import os
from uuid import uuid4

import psycopg
import pytest
from fakes import FakeModel, LangfuseServer, printed, says
from opentelemetry import trace
from opentelemetry.util._once import Once
from psycopg import sql
from psycopg.conninfo import make_conninfo

from invoice_agent import cli
from invoice_agent.cli import main
from invoice_agent.storage import load_answers, load_cases, write_dataset

LANGFUSE = ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL")


@pytest.fixture(autouse=True)
def fresh_tracing(monkeypatch):
    """Start each test without tracing, even on a computer that has the settings for it."""
    for name in (*LANGFUSE, "OTEL_EXPORTER_OTLP_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)
    # A process can only start tracing once, and the tests share one.
    monkeypatch.setattr(trace, "_TRACER_PROVIDER", None)
    monkeypatch.setattr(trace, "_TRACER_PROVIDER_SET_ONCE", Once())


@pytest.fixture
def langfuse_server(monkeypatch):
    """A local server in place of Langfuse, with the settings that lead to it."""
    with LangfuseServer() as server:
        for name, value in zip(LANGFUSE, ("test-public", "test-secret", server.url), strict=True):
            monkeypatch.setenv(name, value)
        yield server


@pytest.fixture(scope="session")
def dataset(tmp_path_factory):
    """A seed 7 dataset on disk. Tests only read it, because writing one takes seconds."""
    root = tmp_path_factory.mktemp("shared") / "data"
    write_dataset(root, 7)
    return root


@pytest.fixture
def run_command(dataset, tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "secret-test-key")
    split = {a.case_id for a in load_answers(dataset) if (a.split, a.variant) == ("dev", "plain")}
    case = next(c for c in load_cases(dataset) if c.case_id in split)

    def run(*replies):
        fake = FakeModel(replies or [says(printed(case.invoice))])
        monkeypatch.setattr(cli, "GeminiModel", lambda name, key: fake)
        folders = ("--data", str(dataset), "--replies", str(tmp_path / "replies"))
        return main(["run", case.case_id, "--search", "words", *folders])

    return run


@pytest.fixture
def database_url():
    """An empty database for one test, on the server that TEST_DATABASE_URL names."""
    server = os.environ.get("TEST_DATABASE_URL")
    if not server:
        if os.environ.get("CI"):
            pytest.fail("CI has to set TEST_DATABASE_URL, so that no database test is skipped.")
        pytest.skip("set TEST_DATABASE_URL to run")
    name = f"test_{uuid4().hex}"
    with psycopg.connect(server, autocommit=True, connect_timeout=3) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            yield make_conninfo(server, dbname=name)
        finally:
            connection.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
            )
