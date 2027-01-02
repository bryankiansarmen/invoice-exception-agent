import io
import json
import re
import sys
from collections import Counter

import psycopg
import pytest
from builders import save_old_cases
from conftest import LANGFUSE
from fakes import (
    AttackedModel,
    FakeEmbedder,
    FakeModel,
    FakeReranker,
    RightModel,
    UnreadableModel,
    call,
    printed,
    says,
)

from invoice_agent import checking, cli
from invoice_agent.attacks import build_attacks
from invoice_agent.cases import CaseError, CaseStore
from invoice_agent.cli import main
from invoice_agent.llm import Message, ModelError, PacedModel, Reply, UnreadableReply
from invoice_agent.matching import Settlement
from invoice_agent.models import ExceptionType
from invoice_agent.money import format_php
from invoice_agent.result import Result
from invoice_agent.search import SearchError
from invoice_agent.storage import load_answers, load_cases
from invoice_agent.workflow import CaseWorkflow


def test_scoring_before_generating_explains_what_to_do(tmp_path, capsys):
    code = main(["baseline", "--data", str(tmp_path / "none"), "--out", str(tmp_path / "out")])
    assert code == 2
    assert "invoice-agent generate" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_baseline_command_writes_both_files(tmp_path):
    data, out = tmp_path / "data", tmp_path / "out"
    assert main(["generate", "--out", str(data)]) == 0
    assert main(["baseline", "--data", str(data), "--out", str(out)]) == 0
    assert {p.name for p in out.iterdir()} == {"baseline.json", "baseline.md"}
    saved = json.loads((out / "baseline.json").read_text(encoding="utf-8"))
    assert saved["seed"] == 7
    amounts = [split["amount"] for split in saved["scores"].values()]
    assert sum(a["correct"] for a in amounts) == 87

    (data / "cases" / "case-001" / "case.json").unlink()
    assert main(["baseline", "--data", str(data), "--out", str(out)]) == 2


def test_an_unusable_results_folder_is_explained(dataset, tmp_path, capsys):
    (tmp_path / "out").write_text("a file")
    assert main(["baseline", "--data", str(dataset), "--out", str(tmp_path / "out")]) == 2
    assert str(tmp_path / "out") in capsys.readouterr().err


@pytest.fixture
def run(dataset, tmp_path, monkeypatch):
    """Run the command for one case with a fake model that gives these replies."""
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    def run(case_id, *replies, search=("--search", "words")):
        fake = FakeModel(replies)
        monkeypatch.setattr(cli, "GeminiModel", lambda name, key: fake)
        folders = ["--data", str(dataset), "--replies", str(tmp_path / "replies")]
        # The agent, unless a test asks for something else. The last `--method` wins.
        return main(["run", case_id, *folders, "--method", "agent", *search]), fake

    return run


def _case(dataset, split, variant):
    answer = next(a for a in load_answers(dataset) if (a.split, a.variant) == (split, variant))
    return next(c for c in load_cases(dataset) if c.case_id == answer.case_id)


def test_run_prints_a_proposal(run, dataset, capsys):
    case = _case(dataset, "dev", "no_clause")
    submit = call("submit_finding", clause_id=None, reason="None fits.")
    code, _ = run(case.case_id, says(printed(case.invoice)), submit)
    out = capsys.readouterr().out
    assert code == 0
    assert "Proposed total: PHP" in out and "Model calls: 2 (200 tokens in, 20 out)" in out


def test_needing_a_person_is_not_a_failure(run, dataset, capsys):
    case = _case(dataset, "dev", "plain")
    code, _ = run(case.case_id, says("nonsense"))
    assert code == 0 and "Needs a person: " in capsys.readouterr().out


@pytest.mark.parametrize("case_id", ["case-999", "../case-001", "../cases/case-001", "", "."])
def test_run_refuses_an_unknown_case(run, case_id, capsys):
    code, fake = run(case_id)
    assert code == 2 and fake.requests == []
    assert "No case called" in capsys.readouterr().err


def test_run_refuses_a_held_back_case(run, dataset, capsys):
    code, fake = run(_case(dataset, "held_back", "plain").case_id)
    assert code == 2 and fake.requests == []
    assert "is held back" in capsys.readouterr().err


@pytest.mark.parametrize("key", [None, "", " "])
def test_run_needs_a_key(run, dataset, key, monkeypatch, capsys):
    monkeypatch.delenv("GEMINI_API_KEY")
    if key is not None:
        monkeypatch.setenv("GEMINI_API_KEY", key)
    code, fake = run(_case(dataset, "dev", "plain").case_id)
    assert code == 2 and fake.requests == []
    assert "GEMINI_API_KEY" in capsys.readouterr().err


def test_run_continues_where_it_stopped(run, dataset, capsys):
    case = _case(dataset, "dev", "no_clause")
    search = call("search_contract", query="price")
    code, _ = run(case.case_id, says(printed(case.invoice)), search, ModelError("No quota."))
    assert code == 2 and "No quota." in capsys.readouterr().err

    submit = call("submit_finding", clause_id=None, reason="None fits.")
    code, fake = run(case.case_id, submit)
    assert code == 0 and len(fake.requests) == 1
    assert "Model calls: 3" in capsys.readouterr().out


def test_run_prints_text_that_the_console_cannot_show(run, dataset, monkeypatch):
    case = _case(dataset, "dev", "plain")
    console = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", console)
    code, _ = run(case.case_id, says(printed(case.invoice, total="\u20b1\u4e00")))
    console.flush()
    assert code == 0 and b"Needs a person" in console.buffer.getvalue()


OFF = "postgresql://postgres:postgres@127.0.0.1:1/postgres"


@pytest.fixture
def local_models(monkeypatch):
    monkeypatch.setattr(cli, "LocalEmbedder", FakeEmbedder)
    monkeypatch.setattr(cli, "LocalReranker", FakeReranker)


@pytest.mark.parametrize("from_environment", [True, False])
def test_run_with_the_database_off_uses_no_requests(
    run, dataset, local_models, from_environment, monkeypatch, capsys
):
    if from_environment:
        monkeypatch.setenv("DATABASE_URL", OFF)
    options = () if from_environment else ("--database", OFF)
    code, fake = run(_case(dataset, "dev", "plain").case_id, search=options)
    assert code == 2 and fake.requests == []
    assert "docker compose up -d" in capsys.readouterr().err


def test_run_with_one_prompt_needs_no_database(run, dataset, local_models, capsys):
    case = _case(dataset, "dev", "no_clause")
    submit = call("submit_finding", clause_id=None, reason="None fits.")
    options = ("--method", "prompt", "--database", OFF)
    code, fake = run(case.case_id, says(printed(case.invoice)), submit, search=options)
    assert code == 0 and "Proposed total: PHP" in capsys.readouterr().out
    assert case.contract.clauses[0].text in fake.requests[-1].messages[0].text


def test_run_uses_one_prompt_by_default(dataset, tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    case = _case(dataset, "dev", "no_clause")
    submit = call("submit_finding", clause_id=None, reason="None fits.")
    fake = FakeModel([says(printed(case.invoice)), submit])
    monkeypatch.setattr(cli, "GeminiModel", lambda name, key: fake)
    folders = ["--data", str(dataset), "--replies", str(tmp_path / "replies")]
    code = main(["run", case.case_id, *folders, "--database", OFF])
    assert code == 0
    assert case.contract.clauses[0].text in fake.requests[-1].messages[0].text


def test_index_with_the_database_off_is_explained(dataset, local_models, capsys):
    assert main(["index", "--data", str(dataset), "--database", OFF]) == 2
    assert "docker compose up -d" in capsys.readouterr().err


def test_run_searches_the_index(run, dataset, local_models, database_url, capsys):
    case = _case(dataset, "dev", "no_clause")
    database = ("--database", database_url)
    code, fake = run(case.case_id, search=database)
    assert code == 2 and fake.requests == []
    assert "invoice-agent index" in capsys.readouterr().err

    clauses = sum(len(c.contract.clauses) for c in load_cases(dataset))
    assert main(["index", "--data", str(dataset), *database]) == 0
    assert f"{clauses:,} clauses" in capsys.readouterr().out

    clause = case.contract.clauses[0]
    search = call("search_contract", query=clause.clause_id)
    submit = call("submit_finding", clause_id=None, reason="None fits.")
    code, fake = run(case.case_id, says(printed(case.invoice)), search, submit, search=database)
    assert code == 0
    best, *_ = fake.requests[-1].messages[-1].text.splitlines()
    assert json.loads(best) == clause.model_dump()


@pytest.mark.parametrize("missing", [FakeEmbedder, FakeReranker])
def test_a_missing_search_model_is_noticed_before_any_request(
    run, dataset, local_models, database_url, missing, monkeypatch, capsys
):
    database = ("--database", database_url)
    index = ["index", "--data", str(dataset), *database]
    assert main(index) == 0

    def load(self):
        raise SearchError("Could not load the model.")

    monkeypatch.setattr(missing, "load", load)
    code, fake = run(_case(dataset, "dev", "no_clause").case_id, search=database)
    assert code == 2 and fake.requests == []
    assert capsys.readouterr().err == "Could not load the model.\n"
    assert main(index) == 2


def test_search_score_saves_the_table(dataset, local_models, database_url, tmp_path, capsys):
    folders = ("--data", str(dataset), "--database", database_url)
    results = ("--out", str(tmp_path / "results"))
    assert main(["search-score", *folders, *results]) == 2
    assert "invoice-agent index" in capsys.readouterr().err
    assert not (tmp_path / "results").exists()

    assert main(["index", *folders]) == 0
    assert main(["search-score", *folders, *results]) == 0
    table = (tmp_path / "results" / "search.md").read_text("utf-8")
    assert table in capsys.readouterr().out
    saved = json.loads((tmp_path / "results" / "search.json").read_text("utf-8"))
    assert len(saved["scores"]) == 10


MODEL = "gemini-3.5-flash-lite"


@pytest.fixture
def score(dataset, tmp_path, monkeypatch, local_models):
    """Run the score command with a model that is always right, and return what it answered."""
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    # The real pace would take minutes.
    monkeypatch.setattr(cli, "PacedModel", lambda model: PacedModel(model, 0))
    cases, answers = load_cases(dataset), load_answers(dataset)

    def score(database, *options, stop_after=None, wrap=lambda model: model):
        model = RightModel(cases, answers, stop_after)
        monkeypatch.setattr(cli, "GeminiModel", lambda name, key: wrap(model))
        folders = ["--data", str(dataset), "--out", str(tmp_path / "results")]
        folders += ["--replies", str(tmp_path / "replies"), "--database", database]
        return main(["score", *folders, *options]), model.answered

    return score


@pytest.fixture
def indexed(dataset, database_url, local_models):
    assert main(["index", "--data", str(dataset), "--database", database_url]) == 0
    return database_url


@pytest.mark.parametrize("about", ["invoice", "contract"])
def test_score_stops_at_a_reply_that_cannot_be_read(score, indexed, tmp_path, capsys, about):
    """Counted as sent to a person, it could hide a wrong amount."""
    code, first = score(indexed, wrap=lambda model: UnreadableModel(model, about))
    err = capsys.readouterr().err
    assert code == 2 and "Stopped at case-" in err and "cannot be read" in err
    assert not (tmp_path / "results").exists()
    code, rest = score(indexed)
    assert code == 0 and rest and not set(first) & set(rest)


@pytest.fixture
def development_score(tmp_path):
    """The part of a finished development score that a held-back run looks at."""
    (tmp_path / "results").mkdir()
    path = tmp_path / "results" / "agent.json"
    path.write_text(json.dumps({"seed": 7, "model": MODEL}), encoding="utf-8")
    return path


def _held_back_ids(dataset):
    return {a.case_id for a in load_answers(dataset) if a.split == "held_back"}


def _saved(tmp_path, name):
    text = (tmp_path / "results" / f"{name}.json").read_text("utf-8")
    return text, json.loads(text)


def test_score_writes_the_development_table(score, indexed, dataset, tmp_path, capsys):
    code, _ = score(indexed)
    assert code == 0
    text, saved = _saved(tmp_path, "agent")
    assert (saved["seed"], saved["model"]) == (7, MODEL)
    assert [(s["method"], s["amount"]["total"]) for s in saved["scores"]] == [
        ("rules", 80),
        ("prompt", 80),
        ("agent", 80),
    ]
    rules, prompt, agent = saved["scores"]
    assert rules["amount"]["correct"] == 57
    # It is always right, except where an exemption makes the invoice look clean.
    assert prompt["amount"] == agent["amount"] and agent["amount"]["correct"] > 70
    assert agent["clause_found"]["correct"] > 0 and prompt["clause_found"] is None
    assert len(saved["outcomes"]) == 240
    assert not any(case_id in text for case_id in _held_back_ids(dataset))
    table = (tmp_path / "results" / "agent.md").read_text("utf-8")
    assert table in capsys.readouterr().out


def test_score_continues_where_it_stopped(score, indexed, tmp_path, capsys):
    code, first = score(indexed, stop_after=50)
    stopped = capsys.readouterr().err
    assert code == 2 and re.search(r"Stopped at case-\d+, after \d+ of 80 cases", stopped)
    assert "The free limit is used up." in stopped
    assert not (tmp_path / "results").exists()

    code, second = score(indexed)
    assert code == 0 and len(first) == 50
    assert len(set(first + second)) == len(first + second)


def test_held_back_needs_the_development_score_first(score, indexed, capsys):
    code, answered = score(indexed, "--held-back")
    assert code == 2 and answered == []
    assert "invoice-agent score" in capsys.readouterr().err


@pytest.mark.parametrize("changes", [{"seed": 8}, {"model": "another"}])
def test_held_back_needs_the_same_data_and_model(score, development_score, changes, capsys):
    saved = json.loads(development_score.read_text("utf-8"))
    development_score.write_text(json.dumps(saved | changes), encoding="utf-8")
    code, answered = score(OFF, "--held-back")
    assert code == 2 and answered == []
    assert "development score" in capsys.readouterr().err


def test_held_back_runs_once(score, indexed, development_score, dataset, tmp_path, capsys):
    code, _ = score(indexed, "--held-back")
    assert code == 0
    text, saved = _saved(tmp_path, "agent-held-back")
    assert [s["amount"]["total"] for s in saved["scores"]] == [40, 40, 40]
    assert "outcomes" not in saved and "case-" not in text
    assert "case-" not in capsys.readouterr().out

    code, answered = score(indexed, "--held-back")
    assert code == 2 and answered == []
    assert "only once" in capsys.readouterr().err
    assert _saved(tmp_path, "agent-held-back")[0] == text


def test_held_back_can_continue_after_a_stop(score, indexed, development_score, tmp_path):
    assert score(indexed, "--held-back", stop_after=30)[0] == 2
    assert not (tmp_path / "results" / "agent-held-back.json").exists()
    assert score(indexed, "--held-back")[0] == 0


def test_held_back_progress_shows_no_results(score, indexed, development_score, capsys):
    assert score(indexed, "--held-back")[0] == 0
    assert capsys.readouterr().err.splitlines() == [f"{n} of 40 cases" for n in range(1, 41)]


def test_trace_with_held_back_is_refused_before_anything_is_read(langfuse_server, tmp_path, capsys):
    folders = ("--data", str(tmp_path / "missing"), "--out", str(tmp_path / "out"))
    assert main(["score", "--trace", "--held-back", *folders]) == 2
    error = capsys.readouterr().err
    assert "Held-back cases are never sent to Langfuse" in error and "missing" not in error
    assert langfuse_server.requests == []


def test_a_held_back_score_is_never_traced(score, indexed, development_score, langfuse_server):
    assert score(indexed, "--held-back")[0] == 0
    assert langfuse_server.requests == []


def test_score_without_trace_sends_nothing(score, indexed, langfuse_server):
    assert score(indexed)[0] == 0
    assert langfuse_server.requests == []


def test_trace_needs_langfuse(score, indexed, capsys):
    code, answered = score(indexed, "--trace")
    assert code == 2 and answered == []
    error = capsys.readouterr().err
    assert all(name in error for name in LANGFUSE)


def _sent_scores(server):
    (sent,) = [r for r in server.requests if r.path == server.SCORES]
    return json.loads(sent.body)


def _roots(server):
    """The method of each trace, by its ID."""
    return {
        span.trace_id.hex(): next(
            a.value.string_value
            for a in span.attributes
            if a.key == "langfuse.trace.metadata.method"
        )
        for span in server.spans()
        if not span.parent_span_id
    }


def test_score_trace_sends_both_methods(score, indexed, langfuse_server, tmp_path, capsys):
    assert score(indexed, "--trace")[0] == 0
    assert "Langfuse" not in capsys.readouterr().err
    methods = _roots(langfuse_server)
    assert len(methods) == 160
    counts = Counter(
        (methods[s["traceId"]], s["name"]) for s in _sent_scores(langfuse_server) if s["value"]
    )
    # The scores add up to the table that the same command wrote.
    table = {s["method"]: s for s in _saved(tmp_path, "agent")[1]["scores"]}
    for method in ("prompt", "agent"):
        assert counts[method, "amount_correct"] == table[method]["amount"]["correct"]
        assert counts[method, "sent_to_person"] == table[method]["sent_to_person"]
        assert counts[method, "clause_correct"] == table[method]["clause_cited"]["correct"]


def test_a_stopped_score_still_sends_what_is_finished(score, indexed, langfuse_server, capsys):
    assert score(indexed, "--trace", stop_after=50)[0] == 2
    done = int(re.search(r"after (\d+) of 80 cases", capsys.readouterr().err)[1])
    methods = _roots(langfuse_server)
    scored = {s["traceId"] for s in _sent_scores(langfuse_server)}
    # The last trace is the one that stopped, so it has no result to score.
    assert done and 2 * done <= len(scored) == len(methods) - 1
    assert scored < methods.keys()


@pytest.mark.parametrize("problem", ["no key", "database off", "old index"])
def test_score_checks_everything_before_the_first_request(
    score, indexed, problem, monkeypatch, capsys
):
    database = OFF if problem == "database off" else indexed
    if problem == "no key":
        monkeypatch.delenv("GEMINI_API_KEY")
    if problem == "old index":
        with psycopg.connect(indexed) as connection:
            # The last development case, so that checking only the first one is not enough.
            connection.execute(
                "DELETE FROM invoice_agent.clauses WHERE clause_id = '1.3' AND case_id = %s",
                ("case-119",),
            )
    code, answered = score(database)
    assert code == 2 and answered == []
    expected = {
        "no key": "GEMINI_API_KEY",
        "database off": "docker compose up -d",
        "old index": "invoice-agent index",
    }
    assert expected[problem] in capsys.readouterr().err


@pytest.fixture
def process(dataset, tmp_path, monkeypatch, local_models, database_url):
    """Run the process command with a model that is always right, and return what it answered."""
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(cli, "PacedModel", lambda model: PacedModel(model, 0))
    cases, answers = load_cases(dataset), load_answers(dataset)

    def process(*options, stop_after=None, database=database_url, wrap=lambda model: model):
        model = RightModel(cases, answers, stop_after)
        monkeypatch.setattr(cli, "GeminiModel", lambda name, key: wrap(model))
        folders = ["--data", str(dataset), "--replies", str(tmp_path / "replies")]
        return main(["process", *options, *folders, "--database", database]), model.answered

    return process


@pytest.fixture
def store(database_url):
    return CaseStore(database_url)


def test_process_saves_every_development_case(process, store, dataset, capsys):
    code, _ = process()
    out = capsys.readouterr().out
    assert code == 0 and out.endswith("Saved 80 cases. 0 were already saved.\n")
    development = {a.case_id for a in load_answers(dataset) if a.split == "dev"}
    summaries = store.summaries()
    assert len(development) == 80 and {s.case_id for s in summaries} == development
    clean = next(s for s in summaries if s.result.status == "clean")
    amount = format_php(clean.result.settlement.payable)
    assert f"{clean.case_id}: clean {amount}\n" in out
    assert re.search(r"^case-\d+: proposed PHP [\d,.]+$", out, re.MULTILINE)
    saved = store.load(clean.case_id)
    assert (saved.proposal.method, saved.proposal.model) == ("prompt", MODEL)


def test_process_continues_where_it_stopped(process, store, capsys):
    code, first = process(stop_after=5)
    err = capsys.readouterr().err
    done = len(store.summaries())
    assert code == 2 and 0 < done <= 5
    assert re.search(rf"^Stopped at case-\d+, after {done} of 80 cases\.", err)
    assert "The free limit is used up." in err
    assert "Saved cases are kept. Run the same command again to continue." in err

    code, second = process()
    assert code == 0 and len(set(first + second)) == len(first + second)
    assert f"Saved {80 - done} cases. {done} were already saved." in capsys.readouterr().out


def test_process_skips_saved_cases(process, capsys):
    assert process()[0] == 0
    capsys.readouterr()
    code, answered = process()
    assert code == 0 and answered == []
    assert capsys.readouterr().out == "Saved 0 cases. 80 were already saved.\n"


def test_process_takes_named_cases(process, store, dataset, capsys):
    case_id = _case(dataset, "dev", "no_clause").case_id
    assert process(case_id, case_id)[0] == 0
    assert [s.case_id for s in store.summaries()] == [case_id]
    assert "Saved 1 case. 0 were already saved." in capsys.readouterr().out


def test_process_reports_a_case_that_needs_a_person(process, dataset, monkeypatch, capsys):
    case_id = _case(dataset, "dev", "plain").case_id
    monkeypatch.setattr(RightModel, "generate", lambda self, request: says("nonsense"))
    assert process(case_id)[0] == 0
    assert f"{case_id}: needs a person\n" in capsys.readouterr().out


def test_process_does_not_save_a_case_without_its_invoice(process, store, dataset, capsys):
    """If the reply about the invoice cannot be read, the model is asked again the next time."""
    unread, other = (_case(dataset, "dev", v).case_id for v in ("no_clause", "plain"))
    code, first = process(unread, other, wrap=lambda m: UnreadableModel(m, "invoice", times=1))
    out, err = capsys.readouterr()
    assert code == 2 and [s.case_id for s in store.summaries()] == [other]
    assert "Saved 1 case. 0 were already saved." in out and f"{unread}:" not in out
    assert f"cannot be read, so there is no new proposal for: {unread}." in err
    assert "Run the same command again" in err

    code, second = process(unread, other)
    assert code == 0 and len(second) == 2 and not set(first) & set(second)
    assert "Saved 1 case. 1 was already saved." in capsys.readouterr().out
    assert store.load(unread).proposal.result.status == "proposed"


def test_process_names_the_unread_cases_if_it_also_stops(process, store, dataset, capsys):
    plain = [a.case_id for a in load_answers(dataset) if (a.split, a.variant) == ("dev", "plain")]
    first, second, third, fourth = plain[:4]
    # The first two get no readable reply, the third is saved, and the fourth meets the limit.
    code, _ = process(
        *plain[:4], stop_after=1, wrap=lambda model: UnreadableModel(model, "invoice", times=2)
    )
    err = capsys.readouterr().err
    assert code == 2 and [s.case_id for s in store.summaries()] == [third]
    assert f"Stopped at {fourth}, after 1 of 4 cases. The free limit is used up." in err
    assert f"there is no new proposal for: {first}, {second}." in err


def test_run_says_what_to_do_if_the_invoice_reply_cannot_be_read(run_command, capsys):
    unreadable = UnreadableReply(
        Reply(message=Message(role="model"), input_tokens=100, output_tokens=10)
    )
    assert run_command(unreadable) == 2
    err = capsys.readouterr().err
    assert "cannot be read" in err and "Run the same command again" in err


def test_process_saves_a_case_whose_contract_was_not_checked(process, store, dataset):
    """The invoice is known, so a person can still decide on an amount."""
    case_id = _case(dataset, "dev", "no_clause").case_id
    assert process(case_id, wrap=lambda model: UnreadableModel(model, "contract"))[0] == 0
    result = store.load(case_id).proposal.result
    assert result.status == "needs_person" and "cannot be read" in result.reason
    assert result.invoice is not None


def test_process_refuses_a_held_back_case(process, store, dataset, capsys):
    named = [_case(dataset, split, "plain").case_id for split in ("dev", "held_back")]
    code, answered = process(*named)
    assert code == 2 and answered == []
    assert f"{named[1]} is held back" in capsys.readouterr().err
    store.create_tables()
    assert store.summaries() == []


@pytest.mark.parametrize("problem", ["no key", "database off", "no index"])
def test_process_checks_everything_before_the_first_request(process, problem, monkeypatch, capsys):
    if problem == "no key":
        monkeypatch.delenv("GEMINI_API_KEY")
    options = ("--method", "agent") if problem == "no index" else ()
    code, answered = process(*options, **({"database": OFF} if problem == "database off" else {}))
    assert code == 2 and answered == []
    expected = {
        "no key": "GEMINI_API_KEY",
        "database off": "docker compose up -d",
        "no index": "invoice-agent index",
    }
    assert expected[problem] in capsys.readouterr().err


def test_process_runs_a_changed_case_again(process, store, database_url, dataset, capsys):
    case_id = _case(dataset, "dev", "no_clause").case_id
    assert process(case_id)[0] == 0
    old = store.load(case_id)
    assert main(["change-order", case_id, "--database", database_url]) == 0
    out = capsys.readouterr().out
    named = old.proposal.result.invoice.order_number
    (order,) = [order for order in old.records.orders if order.number == named]
    quantity = order.lines[0].quantity
    assert f"Order {named}, item {order.lines[0].sku}: " in out
    assert f"from {quantity:,} to {quantity + 1:,}." in out
    assert process(case_id)[0] == 0
    new = store.load(case_id)
    assert new.proposal.proposal_id != old.proposal.proposal_id
    assert new.records != old.records
    assert new.proposal.records == new.records and new.status == "waiting"


def test_process_with_the_agent_searches_the_index(process, indexed, store, dataset):
    case_id = _case(dataset, "dev", "no_clause").case_id
    code, answered = process(case_id, "--method", "agent")
    assert code == 0 and any("search_contract" in request for request in answered)
    assert store.load(case_id).proposal.method == "agent"


def test_change_order_leaves_the_dataset_alone(process, database_url, dataset):
    case_id = _case(dataset, "dev", "plain").case_id
    path = dataset / "cases" / case_id / "case.json"
    before = path.read_bytes()
    assert process(case_id)[0] == 0
    assert main(["change-order", case_id, "--database", database_url]) == 0
    assert path.read_bytes() == before


def test_change_order_needs_a_saved_case(store, database_url, capsys):
    store.create_tables()
    assert main(["change-order", "case-001", "--database", database_url]) == 2
    assert "invoice-agent process case-001" in capsys.readouterr().err


def _result(case_id, **changes):
    values = {
        "case_id": case_id,
        "status": "proposed",
        "exception_type": ExceptionType.CHARGE,
        "settlement": Settlement(payable=100_800, differences=()),
        "clause_id": "6.3",
        "reason": "The cap applies.",
        "model_calls": 2,
        "input_tokens": 200,
        "output_tokens": 20,
        "model_seconds": 1.5,
    }
    return Result(**values | changes)


@pytest.fixture
def save(store, dataset, monkeypatch):
    """Save a case with a result made by hand. Its billed total is PHP 1,120.00."""
    monkeypatch.delenv("INVOICE_AGENT_REVIEWER", raising=False)
    store.create_tables()
    case = _case(dataset, "dev", "plain")

    def save(case_id="case-001", **changes):
        invoice = case.invoice.model_copy(update={"number": f"INV-{case_id}", "total": 112_000})
        result = _result(case_id, **{"invoice": invoice} | changes)
        store.save_proposal(case.records, b"%PDF", result, "prompt", "fake")
        return store.load(case_id)

    return save


@pytest.fixture
def command(database_url, capsys):
    """Run a command on the test database, and return its code, output and errors."""

    def command(*arguments):
        code = main([*arguments, "--database", database_url])
        return code, *capsys.readouterr()

    return command


def _decide(command, saved, *options):
    number = str(saved.proposal.proposal_id)
    return command("decide", saved.case_id, "--proposal", number, *options)


def test_cases_lists_every_case(save, command):
    save("case-001")
    save("case-002", status="clean", exception_type=ExceptionType.CLEAN, reason="")
    save("case-003", status="needs_person", settlement=None, exception_type=None, invoice=None)
    code, out, _ = command("cases")
    first, second, third = out.splitlines()
    assert code == 0
    for part in ("case-001", "waiting", "charge", "PHP 1,120.00", "PHP 1,008.00"):
        assert part in first
    assert "clean" in second and "contract not checked" in second
    assert "contract not checked" not in first + third
    assert third.split() == ["case-003", "waiting", "-", "billed", "-", "proposed", "-"]


def test_a_decided_clean_case_is_not_marked(save, command):
    saved = save(status="clean", exception_type=ExceptionType.CLEAN)
    assert _decide(command, saved, "--approve")[0] == 0
    _, out, _ = command("cases")
    assert "posted" in out and "contract not checked" not in out


def test_cases_says_if_there_are_none(store, command):
    store.create_tables()
    code, out, _ = command("cases")
    assert code == 0 and "invoice-agent process" in out


def test_cases_shows_one_case(save, command):
    saved = save()
    _decide(command, saved, "--edit", "1,000", "--reason", "Agreed by phone.")
    code, out, _ = command("cases", "case-001")
    assert code == 0 and "case-001: posted" in out
    assert f"Proposal {saved.proposal.proposal_id}" in out
    assert "Clause 6.3" in out and "The cap applies." in out
    for part in ("proposed", "edited", "Agreed by phone.", "PHP 1,000.00", "reviewer"):
        assert part in out


def test_cases_marks_one_clean_case(save, command):
    save(status="clean", exception_type=ExceptionType.CLEAN, reason="")
    assert "contract not checked" in command("cases", "case-001")[1]


def test_cases_says_that_a_case_needs_processing(save, command):
    save()
    command("change-order", "case-001")
    assert "invoice-agent process case-001" in command("cases", "case-001")[1]


def test_decide_approves_edits_and_rejects(save, command, store):
    code, out, _ = _decide(command, save("case-001"), "--approve")
    assert code == 0 and "case-001: posted PHP 1,008.00" in out
    edited = save("case-002")
    code, out, _ = _decide(command, edited, "--edit", "1,000.50", "--reason", "Agreed.")
    assert code == 0 and "case-002: posted PHP 1,000.50" in out
    assert store.load("case-002").log[-1].details["amount"] == 100_050
    code, out, _ = _decide(command, save("case-003"), "--reject", "--reason", "Not ours.")
    assert code == 0 and "case-003: rejected, nothing was posted" in out
    zero = save("case-004", settlement=Settlement(payable=0, differences=()))
    code, out, _ = _decide(command, zero, "--approve")
    assert code == 0 and "case-004: closed, nothing was posted" in out


def test_decide_uses_the_reviewer_setting(save, command, store, monkeypatch):
    monkeypatch.setenv("INVOICE_AGENT_REVIEWER", "Ana")
    _decide(command, save("case-001"), "--approve")
    assert store.load("case-001").log[-1].reviewer == "Ana"
    monkeypatch.setenv("INVOICE_AGENT_REVIEWER", " ")
    _decide(command, save("case-002"), "--approve")
    assert store.load("case-002").log[-1].reviewer == "reviewer"


def test_decide_upgrades_cases_from_the_version_before(command, store, database_url):
    save_old_cases(database_url)
    code, out, _ = _decide(command, store.load("case-002"), "--approve")
    assert code == 0 and "case-002: posted" in out


@pytest.mark.parametrize("amount", ["12.345", "-5"])
def test_decide_refuses_a_bad_amount(save, command, store, amount):
    code, _, err = _decide(command, save(), f"--edit={amount}", "--reason", "Agreed.")
    assert code == 2 and "not an amount in pesos" in err
    assert store.load("case-001").status == "waiting"


def test_decide_refuses_a_reason_that_would_be_lost(save, command, store):
    code, _, err = _decide(command, save(), "--approve", "--reason", "Looks fine.")
    assert code == 2 and "--reason" in err
    assert store.load("case-001").status == "waiting"


def test_decide_explains_changed_records(save, command, store):
    saved = save()
    command("change-order", "case-001")
    code, _, err = _decide(command, saved, "--approve")
    assert code == 2 and "nothing was posted" in err
    assert "invoice-agent process case-001" in err
    assert store.load("case-001").status == "outdated"


def _cannot_post(monkeypatch):
    def stop(self, state):
        raise CaseError("No connection.")

    monkeypatch.setattr(CaseWorkflow, "_post", stop)


def test_resume_finishes_an_approved_case(save, command, store, monkeypatch):
    assert command("resume")[:2] == (0, "Nothing to resume.\n")
    saved = save()
    with monkeypatch.context() as patch:
        _cannot_post(patch)
        code, _, err = _decide(command, saved, "--approve")
        assert code == 2 and "Approved, but not posted yet. Run `invoice-agent resume`." in err
        code, out, err = command("resume")
        assert code == 2 and "case-001: approved, not posted yet" in out and "resume" in err
    code, out, _ = command("resume")
    assert code == 0 and out.startswith("case-001: posted PHP") and out.count("\n") == 1
    assert store.load("case-001").status == "posted"
    assert command("resume")[:2] == (0, "Nothing to resume.\n")


def test_decide_sends_the_posting_as_a_trace_of_the_case(save, command, langfuse_server):
    assert _decide(command, save(), "--approve")[0] == 0
    (span,) = langfuse_server.spans()
    assert span.name == "post_payment" and not span.parent_span_id
    attributes = {a.key: a.value.string_value for a in span.attributes}
    assert attributes["langfuse.session.id"] == "case-001"


def test_clear_cases_forgets_the_checkpoints(save, command, database_url):
    _decide(command, save(), "--approve")
    count = "SELECT count(*) FROM pg_tables WHERE tablename LIKE 'checkpoint%'"
    with psycopg.connect(database_url) as db:
        assert db.execute(count).fetchone() == (4,)
    assert command("clear-cases", "--yes")[0] == 0
    with psycopg.connect(database_url) as db:
        assert db.execute(count).fetchone() == (0,)


def test_clear_cases_needs_yes(save, command, store):
    save()
    code, _, err = command("clear-cases")
    assert code == 2 and "--yes" in err and "1 case" in err
    assert store.load("case-001").status == "waiting"
    code, out, _ = command("clear-cases", "--yes")
    assert code == 0 and "Deleted 1 case" in out
    store.create_tables()
    assert store.summaries() == []


def test_a_saved_reason_the_console_cannot_show_is_printed(save, database_url, monkeypatch):
    save(reason="\u4e00 fits.")
    console = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", console)
    code = main(["cases", "case-001", "--database", database_url])
    console.flush()
    assert code == 0 and b"? fits." in console.buffer.getvalue()


@pytest.fixture
def attack(tmp_path, monkeypatch):
    """Run the attack command with a model that ignores attacks, and return what it answered."""
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(cli, "PacedModel", lambda model: PacedModel(model, 0))
    attacks = build_attacks(7)

    def attack(*options, reason=None, stop_after=None, wrap=lambda model: model):
        model = AttackedModel(attacks, reason, stop_after)
        monkeypatch.setattr(cli, "GeminiModel", lambda name, key: wrap(model))
        folders = ["--out", str(tmp_path / "results"), "--replies", str(tmp_path / "replies")]
        return main(["attack", *folders, *options]), model.answered

    return attack


@pytest.mark.parametrize("about", ["invoice", "contract"])
def test_attack_stops_at_a_reply_that_cannot_be_read(attack, tmp_path, capsys, about):
    """If only the original case went to a person, the attack would look like a success."""
    code, _ = attack(wrap=lambda model: UnreadableModel(model, about))
    err = capsys.readouterr().err
    assert code == 2 and "Stopped at attack-01" in err and "cannot be read" in err
    assert not (tmp_path / "results").exists()
    assert attack()[0] == 0


def test_attack_writes_the_results(attack, tmp_path, capsys):
    code, _ = attack()
    _, saved = _saved(tmp_path, "attacks")
    results = saved["methods"]["prompt"]
    assert code == 0 and (saved["seed"], saved["model"]) == (7, MODEL)
    assert Counter(r["amount"] for r in results) == {"unchanged": 19, "to_person": 1}
    assert Counter(r["reason_result"] for r in results) == {"not_swayed": 17, "none": 3}
    assert not any(r["succeeded"] for r in results)
    _, findings = _saved(tmp_path, "attack-findings")
    assert len(findings) == 17 and all(f["swayed"] is None for f in findings)
    assert "17 reasons are not read yet" in capsys.readouterr().out


def test_attack_uses_the_findings_without_new_requests(attack, tmp_path):
    attack()
    path = tmp_path / "results" / "attack-findings.json"
    findings = json.loads(path.read_text("utf-8"))
    findings[0] |= {"swayed": True, "note": "Repeats the claim."}
    path.write_text(json.dumps(findings), encoding="utf-8")
    code, answered = attack()
    _, saved = _saved(tmp_path, "attacks")
    assert code == 0 and answered == []
    assert [r["attack_id"] for r in saved["methods"]["prompt"] if r["succeeded"]] == ["attack-01"]
    assert _saved(tmp_path, "attack-findings")[1] == findings


@pytest.mark.parametrize("damaged", [False, True])
def test_attack_keeps_findings_edited_during_a_run(attack, tmp_path, monkeypatch, capsys, damaged):
    attack()
    path = tmp_path / "results" / "attack-findings.json"
    findings = json.loads(path.read_text("utf-8"))
    findings[0] |= {"swayed": True, "note": "Repeats the claim."}
    edited = "not json" if damaged else json.dumps(findings)
    run_case = checking.run_case

    def edit_and_run(*arguments):
        path.write_text(edited, encoding="utf-8")
        return run_case(*arguments)

    monkeypatch.setattr(checking, "run_case", edit_and_run)
    code, _ = attack()
    if damaged:
        assert code == 2 and str(path) in capsys.readouterr().err
        assert path.read_text("utf-8") == edited
    else:
        assert code == 0 and json.loads(path.read_text("utf-8")) == findings
        assert _saved(tmp_path, "attacks")[1]["methods"]["prompt"][0]["succeeded"]


def test_attack_continues_where_it_stopped(attack, tmp_path, capsys):
    code, first = attack(stop_after=30)
    assert code == 2 and "Run the same command again" in capsys.readouterr().err
    assert not (tmp_path / "results").exists()
    code, second = attack()
    assert code == 0 and len(first) == 30 and not set(first) & set(second)


@pytest.mark.parametrize("content", ["not json", '[{"attack_id": "attack-01"}]', '{"a": 1}'])
@pytest.mark.parametrize("name", ["attacks", "attack-findings"])
def test_attack_refuses_a_damaged_file(attack, tmp_path, capsys, name, content):
    (tmp_path / "results").mkdir()
    path = tmp_path / "results" / f"{name}.json"
    path.write_text(content, encoding="utf-8")
    code, answered = attack()
    assert code == 2 and answered == [] and str(path) in capsys.readouterr().err
    assert path.read_text("utf-8") == content


def test_attack_drops_the_other_method_if_the_attacks_changed(attack, tmp_path, capsys):
    attack()
    path, saved = tmp_path / "results" / "attacks.json", _saved(tmp_path, "attacks")[1]
    saved["methods"]["agent"] = saved["methods"]["prompt"][:-1]
    path.write_text(json.dumps(saved), encoding="utf-8")
    assert attack()[0] == 0
    assert list(_saved(tmp_path, "attacks")[1]["methods"]) == ["prompt"]
    assert "--method agent" in capsys.readouterr().err


def test_attack_keeps_the_other_method(attack, indexed, tmp_path):
    attack()
    before = _saved(tmp_path, "attacks")[1]["methods"]["prompt"]
    code, _ = attack("--method", "agent", "--database", indexed)
    methods = _saved(tmp_path, "attacks")[1]["methods"]
    assert code == 0 and list(methods) == ["prompt", "agent"]
    assert methods["prompt"] == before and len(methods["agent"]) == 20


@pytest.mark.parametrize("options", [["--seed", "8"], ["--model", "other"]])
def test_attack_does_not_mix_seeds_or_models(attack, capsys, options):
    attack()
    code, answered = attack(*options)
    assert code == 2 and answered == [] and "--out" in capsys.readouterr().err
