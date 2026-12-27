import io
import json
import sys

import pytest
from fakes import FakeEmbedder, FakeModel, FakeReranker, call, printed, says

from invoice_agent import cli
from invoice_agent.cli import main
from invoice_agent.llm import ModelError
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
        return main(["run", case_id, *folders, *search]), fake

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
