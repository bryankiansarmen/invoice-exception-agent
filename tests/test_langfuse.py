import json
from base64 import b64encode
from datetime import UTC, datetime

import httpx
import pytest
from conftest import LANGFUSE
from fakes import FakeModel, printed, says
from opentelemetry import trace
from test_tracing import CASES, KIND, _find, _investigation, _of_kind, _run, _traced

from invoice_agent import cli, langfuse_client, prompts
from invoice_agent.langfuse_client import (
    Account,
    Score,
    account_from_environment,
    commit,
    send_scores,
)
from invoice_agent.llm import ModelError
from invoice_agent.pdf import render_invoice
from invoice_agent.prompts import EXTRACT_INVOICE, TEXTS, text_hash
from invoice_agent.run import run_case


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
    shown = capsys.readouterr()
    assert "Clean match" in shown.out
    lines = sorted(shown.err.splitlines())
    assert len(lines) == 2
    assert "Langfuse" in lines[0] and "OTEL_EXPORTER_OTLP_ENDPOINT" in lines[1]


@pytest.fixture
def lock(tmp_path, monkeypatch):
    """A lock file with version 3 of every prompt."""
    path = tmp_path / "prompts.lock.json"
    known = {name: {"hash": text_hash(text), "version": 3} for name, text in TEXTS.items()}
    path.write_text(json.dumps(known), encoding="utf-8")
    monkeypatch.setattr(prompts, "LOCK", path)
    return path


def test_every_span_names_the_case(monkeypatch):
    monkeypatch.setattr(langfuse_client, "commit", lambda: "abc1234")
    case = _find("no_clause")
    _, spans = _traced(lambda: _run(case, *_investigation(case)))
    assert len(spans) == 6
    for span in spans:
        assert span.attributes["langfuse.trace.name"] == case.case_id
        assert span.attributes["langfuse.session.id"] == case.case_id
        assert span.attributes["langfuse.trace.metadata.method"] == "agent"
        assert span.attributes["langfuse.trace.metadata.commit"] == "abc1234"


def test_the_method_is_prompt_without_a_search():
    case = _find("no_clause")
    pdf = render_invoice(case.invoice, case.layout)
    replies = _investigation(case)
    model = FakeModel([replies[0], replies[-1]])
    _, spans = _traced(lambda: run_case(case.case_id, case.records, pdf, model, None))
    assert len(spans) == 3
    assert {s.attributes["langfuse.trace.metadata.method"] for s in spans} == {"prompt"}


def test_two_cases_in_one_process_do_not_mix():
    cases = [c for c, a in CASES if a.variant == "no_clause"][:2]
    _, spans = _traced(lambda: [_run(case, *_investigation(case)) for case in cases])
    names = {s.context.trace_id: s.name for s in _of_kind(spans, "AGENT")}
    assert sorted(names.values()) == sorted(case.case_id for case in cases)
    for span in spans:
        assert span.attributes["langfuse.session.id"] == names[span.context.trace_id]


def test_the_case_gets_past_a_span_of_another_library():
    def nested():
        with trace.get_tracer("invoice_agent").start_as_current_span("ours") as ours:
            ours.set_attributes({"langfuse.session.id": "case-001", "output.value": "secret"})
            with trace.get_tracer("mcp").start_as_current_span("theirs"):
                trace.get_tracer("invoice_agent").start_span("inner").end()

    _, spans = _traced(nested)
    inner = next(s for s in spans if s.name == "inner")
    assert dict(inner.attributes) == {"langfuse.session.id": "case-001"}


def test_the_commit_is_the_one_of_this_repository():
    commit.cache_clear()
    # In full: Langfuse reads a short one like 3612e42 as a number.
    assert commit() is None or len(commit().removesuffix("-dirty")) == 40


@pytest.mark.parametrize("problem", ["no git", "no repository"])
def test_an_unknown_commit_is_left_out(problem, tmp_path, monkeypatch):
    commit.cache_clear()
    if problem == "no git":
        monkeypatch.setenv("PATH", str(tmp_path))
    else:
        monkeypatch.setattr(langfuse_client, "_FOLDER", tmp_path)
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    case = _find("plain")
    _, spans = _traced(lambda: _run(case, says(printed(case.invoice))))
    commit.cache_clear()
    assert spans and "langfuse.session.id" in spans[0].attributes
    assert not any("langfuse.trace.metadata.commit" in s.attributes for s in spans)


def test_each_span_has_its_type():
    case = _find("no_clause")
    _, spans = _traced(lambda: _run(case, *_investigation(case)))
    types = {s.attributes[KIND]: s.attributes["langfuse.observation.type"] for s in spans}
    assert types == {"AGENT": "span", "LLM": "generation", "TOOL": "tool"}


def test_a_model_call_names_its_prompt_version(lock):
    case = _find("no_clause")
    _, spans = _traced(lambda: _run(case, *_investigation(case)))
    models = _of_kind(spans, "LLM")
    names = [s.attributes["langfuse.observation.prompt.name"] for s in models]
    assert names == ["extract-invoice", "search-contract", "search-contract"]
    assert all(s.attributes["langfuse.observation.prompt.version"] == 3 for s in models)
    assert all(
        s.attributes["prompt_hash"] == text_hash(TEXTS[n])
        for s, n in zip(models, names, strict=True)
    )


def test_a_changed_prompt_has_only_its_hash(lock):
    old = {name: {"hash": text_hash("old"), "version": 3} for name in TEXTS}
    lock.write_text(json.dumps(old), encoding="utf-8")
    case = _find("no_clause")
    _, spans = _traced(lambda: _run(case, *_investigation(case)))
    models = _of_kind(spans, "LLM")
    assert models[0].attributes["prompt_hash"] == text_hash(EXTRACT_INVOICE)
    assert not any("observation.prompt" in key for key in models[0].attributes)


def _run_with(on_trace):
    case = _find("plain")
    pdf = render_invoice(case.invoice, case.layout)
    model = FakeModel([says(printed(case.invoice))])
    return run_case(case.case_id, case.records, pdf, model, None, on_trace)


def test_on_trace_gets_the_id_of_the_trace():
    ids = []
    _, spans = _traced(lambda: _run_with(ids.append))
    assert ids == [f"{spans[0].context.trace_id:032x}"]


def test_on_trace_is_not_called_without_tracing():
    ids = []
    _run_with(ids.append)
    assert ids == []


TRACES = "/api/public/otel/v1/traces"
SCORES = "/api/public/scores"


def _score_requests(server):
    return [r for r in server.requests if r.path == SCORES]


def test_a_run_sends_its_scores_in_one_request(run_command, langfuse_server, capsys):
    assert run_command() == 0
    assert capsys.readouterr().err == ""
    (sent,) = _score_requests(langfuse_server)
    assert (
        sent.headers["Authorization"] == f"Basic {b64encode(b'test-public:test-secret').decode()}"
    )
    (trace_id,) = {span.trace_id.hex() for span in langfuse_server.spans()}
    scores = json.loads(sent.body)
    assert {s["name"]: s["value"] for s in scores} == {"amount_correct": 1, "sent_to_person": 0}
    for score in scores:
        assert score["dataType"] == "BOOLEAN"
        assert score["traceId"] == trace_id
        assert score["id"] == f"{trace_id}-{score['name']}"
        assert datetime.fromisoformat(score["timestamp"]).tzinfo


def test_the_same_scores_are_sent_with_the_same_id_and_time(langfuse_server):
    account = account_from_environment()
    scores = [Score("a" * 32, "amount_correct", True, datetime(2027, 1, 1, tzinfo=UTC))]
    send_scores(account, scores)
    send_scores(account, scores)
    first, second = _score_requests(langfuse_server)
    assert first.body == second.body


def test_a_refused_key_gives_one_line_and_no_scores(run_command, langfuse_server, capsys):
    langfuse_server.answers[TRACES] = (401, {})
    langfuse_server.answers[SCORES] = (401, {})
    assert run_command() == 0
    (line,) = capsys.readouterr().err.splitlines()
    assert "Langfuse" in line
    assert _score_requests(langfuse_server) == []


def test_rejected_scores_are_counted(run_command, langfuse_server, capsys):
    langfuse_server.answers[SCORES] = (207, {"accepted": 1, "rejected": 1, "errors": []})
    assert run_command() == 0
    assert capsys.readouterr().err == "Langfuse did not accept 1 of 2 scores.\n"
    assert len(_score_requests(langfuse_server)) == 1


@pytest.mark.parametrize("answer", [(500, {"message": "test-secret"}), (207, {}), (302, {})])
def test_a_failed_score_request_gives_one_line(run_command, langfuse_server, answer, capsys):
    langfuse_server.answers[SCORES] = answer
    assert run_command() == 0
    assert capsys.readouterr().err == (
        f"Langfuse did not confirm the scores (status {answer[0]}). "
        "This does not change the result.\n"
    )


def test_a_lost_score_answer_is_named(run_command, langfuse_server, monkeypatch, capsys):
    def lose_the_answer(*args, **options):
        raise httpx.ReadTimeout("test-secret")

    monkeypatch.setattr(httpx, "post", lose_the_answer)
    assert run_command() == 0
    assert capsys.readouterr().err == (
        "Langfuse did not confirm the scores (ReadTimeout). This does not change the result.\n"
    )


@pytest.mark.parametrize("address", ["cloud.langfuse.com", "http://[", "http://127.0.0.1:x"])
def test_a_wrong_address_gives_one_line(run_command, langfuse_server, address, monkeypatch, capsys):
    monkeypatch.setenv("LANGFUSE_BASE_URL", address)
    assert run_command() == 0
    (line,) = capsys.readouterr().err.splitlines()
    assert "Langfuse" in line


@pytest.mark.parametrize("phoenix", [False, True])
def test_a_run_without_langfuse_reads_no_answers(run_command, phoenix, monkeypatch):
    monkeypatch.setattr(cli, "load_answers", lambda data: pytest.fail("read the answers"))
    if phoenix:
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:1")
    assert run_command() == 0


def test_a_failed_run_sends_no_folder_and_no_error_text(run_command, langfuse_server, capsys):
    # An error can name a folder, and a folder can hold the name of a person.
    folder = str(langfuse_client._FOLDER)
    assert run_command(ModelError(f"Could not read {folder}")) == 2
    assert folder in capsys.readouterr().err
    failed = [s for s in langfuse_server.spans() if s.status.code == 2]
    assert {s.status.message for s in failed} == {"ModelError"} and len(failed) == 2
    assert not any(s.events for s in failed)
    for sent in langfuse_server.requests:
        assert json.dumps(folder)[1:-1].encode() not in sent.body
        assert folder.encode() not in sent.body and b"Traceback" not in sent.body


@pytest.mark.parametrize(
    "setting", [("OTEL_SDK_DISABLED", "true"), ("OTEL_TRACES_SAMPLER", "always_off")]
)
def test_a_run_works_with_opentelemetry_switched_off(
    run_command, langfuse_server, setting, monkeypatch, capsys
):
    monkeypatch.setenv(*setting)
    assert run_command() == 0
    assert "Clean match" in capsys.readouterr().out
    assert langfuse_server.requests == []


def test_the_address_is_not_shown_because_it_can_be_a_key(langfuse_server, monkeypatch, capsys):
    monkeypatch.setenv("LANGFUSE_BASE_URL", "test-secret")
    assert cli.main(["sync-prompts"]) == 2
    error = capsys.readouterr().err
    assert "LANGFUSE_BASE_URL" in error and "test-secret" not in error
