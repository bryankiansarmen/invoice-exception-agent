import io
import json
import re
import sys

import psycopg
import pytest
from fakes import FakeEmbedder, FakeModel, FakeReranker, RightModel, call, printed, says

from invoice_agent import cli
from invoice_agent.cases import CaseStore
from invoice_agent.cli import main
from invoice_agent.llm import ModelError, PacedModel
from invoice_agent.money import format_php
from invoice_agent.search import SearchError
from invoice_agent.storage import load_answers, load_cases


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

    def score(database, *options, stop_after=None):
        model = RightModel(cases, answers, stop_after)
        monkeypatch.setattr(cli, "GeminiModel", lambda name, key: model)
        folders = ["--data", str(dataset), "--out", str(tmp_path / "results")]
        folders += ["--replies", str(tmp_path / "replies"), "--database", database]
        return main(["score", *folders, *options]), model.answered

    return score


@pytest.fixture
def indexed(dataset, database_url, local_models):
    assert main(["index", "--data", str(dataset), "--database", database_url]) == 0
    return database_url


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

    def process(*options, stop_after=None, database=database_url):
        model = RightModel(cases, answers, stop_after)
        monkeypatch.setattr(cli, "GeminiModel", lambda name, key: model)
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
