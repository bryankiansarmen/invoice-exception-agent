import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fakes import FakeModel, LangfuseServer, call, calls, printed, says, word_search
from opentelemetry import trace
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from test_agent import _right

from invoice_agent import cli
from invoice_agent.generator import generate
from invoice_agent.llm import Message, ModelError, Reply, SavedReplies, UnreadableReply
from invoice_agent.pdf import render_invoice
from invoice_agent.run import run_case
from invoice_agent.tracing import phoenix_exporter, start_tracing

CASES = [(c, a) for c, a in generate(7) if a.split == "dev"]
SUBMIT = call("submit_finding", clause_id=None, reason="None fits.")
KIND = "openinference.span.kind"


def _find(variant):
    return next(c for c, a in CASES if a.variant == variant)


def _run(case, *replies, model=None):
    pdf = render_invoice(case.invoice, case.layout)
    model = model or FakeModel(replies)
    return run_case(case.case_id, case.records, pdf, model, word_search(case.records))


def _traced(run):
    """What `run` returns or raises, and the spans it leaves."""
    exporter = InMemorySpanExporter()
    stop = start_tracing({"test": exporter})
    try:
        outcome = run()
    except Exception as error:
        outcome = error
    stop()
    return outcome, exporter.get_finished_spans()


def _of_kind(spans, kind):
    return [s for s in spans if s.attributes[KIND] == kind]


def _investigation(case):
    return [
        says(printed(case.invoice)),
        calls(("search_contract", {"query": "price"}), ("get_clause", {"clause_id": "99.9"})),
        SUBMIT,
    ]


def test_a_run_is_one_trace():
    case = _find("no_clause")
    result, spans = _traced(lambda: _run(case, *_investigation(case)))
    (root,) = _of_kind(spans, "AGENT")
    assert root.name == case.case_id and root.parent is None
    assert root.attributes["result.status"] == "proposed"
    assert root.attributes["result.exception_type"] == result.exception_type.value
    others = [s for s in spans if s is not root]
    assert len(others) == 5
    assert all(s.parent.span_id == root.context.span_id for s in others)


def test_the_clause_and_amendment_are_on_the_run():
    case, answer = next((c, a) for c, a in CASES if a.amended_by)
    replies = [says(printed(case.invoice)), _right(answer, case)]
    result, spans = _traced(lambda: _run(case, *replies))
    (root,) = _of_kind(spans, "AGENT")
    assert result.clause_id == answer.clause_id
    assert root.attributes["result.clause_id"] == answer.clause_id
    assert root.attributes["result.amended_by"] == answer.amended_by


def test_model_calls_show_their_tokens():
    case = _find("no_clause")
    result, spans = _traced(lambda: _run(case, *_investigation(case)))
    models = _of_kind(spans, "LLM")
    assert len(models) == result.model_calls == 3
    assert {s.attributes["llm.model_name"] for s in models} == {"fake"}
    for name, total in (("prompt", result.input_tokens), ("completion", result.output_tokens)):
        assert sum(s.attributes[f"llm.token_count.{name}"] for s in models) == total > 0
    assert "None fits." in models[-1].attributes["output.value"]


def test_tool_calls_show_their_arguments_and_results():
    case = _find("no_clause")
    _, spans = _traced(lambda: _run(case, *_investigation(case)))
    search, clause = _of_kind(spans, "TOOL")
    assert (search.name, clause.name) == ("search_contract", "get_clause")
    assert json.loads(search.attributes["input.value"]) == {"query": "price"}
    assert "clause_id" in search.attributes["output.value"]
    assert "No clause 99.9" in clause.attributes["output.value"]


def test_saved_replies_are_marked_and_keep_their_time(tmp_path):
    case = _find("plain")
    reply = says(printed(case.invoice)).model_copy(update={"seconds": 1.5})
    fake = FakeModel([reply])

    def both():
        return [_run(case, model=SavedReplies(fake, tmp_path)) for _ in range(2)]

    results, spans = _traced(both)
    assert [s.attributes["reply.saved"] for s in _of_kind(spans, "LLM")] == [False, True]
    assert [s.attributes["reply.seconds"] for s in _of_kind(spans, "LLM")] == [1.5, 1.5]
    assert [r.model_seconds for r in results] == [1.5, 1.5]


def test_a_model_error_marks_the_run():
    case = _find("no_clause")
    replies = [says(printed(case.invoice)), ModelError("No quota.")]
    error, spans = _traced(lambda: _run(case, *replies))
    assert isinstance(error, ModelError)
    (root,) = _of_kind(spans, "AGENT")
    assert root.status.status_code is StatusCode.ERROR
    # Without its text, which can name a folder.
    assert root.status.description == "ModelError"


def test_the_pdf_is_not_in_the_trace():
    case = _find("no_clause")
    _, spans = _traced(lambda: _run(case, *_investigation(case)))
    first = _of_kind(spans, "LLM")[0]
    assert "Copy this invoice." in first.attributes["input.value"]
    # "%PDF" as it is, and in base64.
    everything = "".join(span.to_json() for span in spans)
    assert "%PDF" not in everything and "JVBER" not in everything


def test_tracing_does_not_change_the_result():
    case = _find("no_clause")
    traced, spans = _traced(lambda: _run(case, *_investigation(case)))
    trace._TRACER_PROVIDER = None
    assert spans and _run(case, *_investigation(case)) == traced


@pytest.mark.parametrize("endpoint", [None, "", " "])
def test_tracing_is_off_without_an_endpoint(run_command, endpoint, monkeypatch):
    monkeypatch.setattr(cli, "start_tracing", lambda exporters: pytest.fail("tracing started"))
    if endpoint is not None:
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
    assert run_command() == 0


@pytest.mark.parametrize("replies", [(), (ModelError("No quota."),)])
def test_the_command_sends_the_trace_without_the_key(run_command, replies, monkeypatch):
    exporter = InMemorySpanExporter()
    endpoints = []
    monkeypatch.setattr(
        cli, "phoenix_exporter", lambda endpoint: endpoints.append(endpoint) or exporter
    )
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:6006")
    assert run_command(*replies) == (2 if replies else 0)
    assert endpoints == ["http://127.0.0.1:6006"]
    spans = exporter.get_finished_spans()
    assert len(_of_kind(spans, "AGENT")) == 1
    assert "secret-test-key" not in "".join(span.to_json() for span in spans)


@pytest.mark.parametrize("endpoint", ["http://127.0.0.1:1", "nonsense"])
def test_a_run_finishes_when_nothing_receives_the_trace(
    run_command, endpoint, monkeypatch, capsys, caplog
):
    run_command()  # So that both are timed with the same work left to do.
    started = time.monotonic()
    run_command()
    usual = time.monotonic() - started
    capsys.readouterr()

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
    started = time.monotonic()
    assert run_command() == 0
    assert time.monotonic() - started - usual < 6
    printed_text = capsys.readouterr()
    assert "Clean match" in printed_text.out
    assert len(printed_text.err.splitlines()) == 1 and "trace" in printed_text.err
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_only_the_first_failure_is_waited_for(capsys):
    stop = start_tracing({"test": phoenix_exporter("http://127.0.0.1:1")})
    started = time.monotonic()
    # More than one batch.
    for _ in range(1200):
        trace.get_tracer("invoice_agent").start_span("x").end()
    assert stop() == {"test"}
    assert time.monotonic() - started < 6
    assert len(capsys.readouterr().err.splitlines()) == 1


@pytest.mark.parametrize(
    "switch",
    ["LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING", "LANGCHAIN_HANDLER"],
)
def test_nothing_is_sent_to_langsmith(switch):
    """LangGraph would send the invoice and the contract if these settings are on the computer."""
    with LangfuseServer() as server:  # Any server that keeps what it receives.
        settings = {switch: "true", "LANGSMITH_ENDPOINT": server.url, "LANGSMITH_API_KEY": "test"}
        # In a new process, because the library remembers the settings it has read.
        done = subprocess.run(
            [sys.executable, str(Path(__file__).with_name("langsmith_process.py"))],
            env={**os.environ, **settings},
            capture_output=True,
            text=True,
            check=True,
        )
        assert done.stdout == "proposed\n"
        assert [request.path for request in server.requests] == []


def test_an_unreadable_reply_still_shows_its_tokens():
    used = Reply(message=Message(role="model"), input_tokens=100, output_tokens=10)
    _, spans = _traced(lambda: _run(_find("plain"), UnreadableReply(used)))
    (span,) = _of_kind(spans, "LLM")
    assert span.status.status_code is StatusCode.ERROR
    assert span.attributes.get("llm.token_count.total") == 110
