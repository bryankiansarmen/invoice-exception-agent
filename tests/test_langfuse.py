from base64 import b64encode

import pytest
from conftest import LANGFUSE

from invoice_agent.langfuse_client import Account, account_from_environment


@pytest.mark.parametrize("value", [None, "", " "])
def test_no_settings_means_no_langfuse(value, monkeypatch):
    # Compose passes a variable that is not set as empty text.
    if value is not None:
        for name in LANGFUSE:
            monkeypatch.setenv(name, value)
    assert account_from_environment() is None


@pytest.mark.parametrize("missing", LANGFUSE)
def test_a_missing_setting_is_named(run_command, langfuse_server, missing, monkeypatch, capsys):
    monkeypatch.setenv(missing, "")
    assert run_command() == 2
    error = capsys.readouterr().err
    assert missing in error and "test-secret" not in error
    assert not any(name in error for name in LANGFUSE if name != missing)
    assert langfuse_server.requests == []


def test_the_account_hides_its_keys():
    shown = repr(Account("http://x", "test-public", "test-secret"))
    assert "http://x" in shown and "test-secret" not in shown and "test-public" not in shown


@pytest.mark.parametrize("end", ["", "/"])
def test_a_run_is_sent_to_langfuse(run_command, langfuse_server, end, monkeypatch, capsys):
    monkeypatch.setenv("LANGFUSE_BASE_URL", langfuse_server.url + end)
    assert run_command() == 0
    assert capsys.readouterr().err == ""
    sent = next(r for r in langfuse_server.requests if r.path == "/api/public/otel/v1/traces")
    assert (
        sent.headers["Authorization"] == f"Basic {b64encode(b'test-public:test-secret').decode()}"
    )
    assert sent.headers["x-langfuse-ingestion-version"] == "4"
    # "%PDF" as it is, and in base64.
    for unwanted in (b"%PDF", b"JVBER", b"test-secret", b"secret-test-key"):
        assert unwanted not in sent.body
    assert langfuse_server.spans()


def test_each_destination_fails_alone(run_command, langfuse_server, monkeypatch, capsys):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:1")
    assert run_command() == 0
    (line,) = capsys.readouterr().err.splitlines()
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" in line
    assert langfuse_server.spans()


def test_both_destinations_can_fail(run_command, langfuse_server, monkeypatch, capsys):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:1")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://127.0.0.1:1")
    assert run_command() == 0
    printed = capsys.readouterr()
    assert "Clean match" in printed.out
    lines = sorted(printed.err.splitlines())
    assert len(lines) == 2
    assert "Langfuse" in lines[0] and "OTEL_EXPORTER_OTLP_ENDPOINT" in lines[1]
