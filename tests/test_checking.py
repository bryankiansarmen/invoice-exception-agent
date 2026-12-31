import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from fakes import PromptModel

from invoice_agent import cli
from invoice_agent.attacks import build_attacks
from invoice_agent.cli import main
from invoice_agent.llm import PacedModel
from invoice_agent.storage import load_answers, load_cases

RESULTS = Path(__file__).parent.parent / "results"


@pytest.fixture
def folders(tmp_path):
    # The real results, because they have the agent's part.
    shutil.copytree(RESULTS, tmp_path / "results")
    return SimpleNamespace(
        results=tmp_path / "results", replies=tmp_path / "replies", cache=tmp_path / "cache"
    )


@pytest.fixture
def rescore(dataset, folders, monkeypatch):
    """Run the command with a model that ignores attacks, and return what it answered."""
    cases, answers, attacks = load_cases(dataset), load_answers(dataset), build_attacks(7)

    def rescore(*options, stop_after=None):
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        monkeypatch.setattr(cli, "PacedModel", lambda model: PacedModel(model, 0))
        model = PromptModel(cases, answers, attacks, stop_after)
        monkeypatch.setattr(cli, "GeminiModel", lambda name, key: model)
        paths = ["--data", str(dataset), "--out", str(folders.results)]
        paths += ["--replies", str(folders.replies), "--cache", str(folders.cache)]
        return main(["rescore", *paths, *options]), model.answered

    return rescore


def _json(path):
    return json.loads(path.read_text("utf-8"))


def _contents(folder):
    return {path.name: path.read_bytes() for path in folder.iterdir()}


def _extra_reply(folders):
    folders.replies.mkdir()
    extra = folders.replies / "old.json"
    extra.write_text("{}", encoding="utf-8")
    return extra


def test_rescore_sends_each_request_once(rescore, folders):
    code, answered = rescore()
    assert code == 0 and len(answered) == len(set(answered)) > 0
    assert len(list(folders.replies.iterdir())) == len(answered)
    after = _contents(folders.results)
    assert rescore() == (0, [])
    assert _contents(folders.results) == after


def test_rescore_keeps_the_agents_results(rescore, folders):
    def parts():
        scores, attacks = (_json(folders.results / f"{n}.json") for n in ("agent", "attacks"))
        by_method = {
            method: [o for o in scores["outcomes"] if o["method"] == method]
            for method in ("rules", "prompt", "agent")
        }
        return by_method, attacks["methods"]

    before, attacks_before = parts()
    assert rescore()[0] == 0
    after, attacks_after = parts()
    assert after["rules"] == before["rules"] and after["agent"] == before["agent"]
    assert after["prompt"] != before["prompt"] and len(after["prompt"]) == 80
    assert attacks_after["agent"] == attacks_before["agent"]
    assert attacks_after["prompt"] != attacks_before["prompt"]


def test_rescore_lists_the_reasons_to_read(rescore, folders, capsys):
    path = folders.results / "attack-findings.json"
    before = _json(path)
    assert rescore()[0] == 0
    out = capsys.readouterr().out
    findings = _json(path)
    new = findings[len(before) :]
    assert findings[: len(before)] == before
    assert new and all(finding["swayed"] is None for finding in new)
    assert all(f"{f['attack_id']}: {f['reason']}" in out for f in new)
    assert str(path) in out


def test_rescore_removes_replies_that_no_case_uses(rescore, folders):
    extra = _extra_reply(folders)
    assert rescore()[0] == 0
    assert not extra.exists()


def test_rescore_stopped_halfway_changes_no_results(rescore, folders, capsys):
    extra = _extra_reply(folders)
    before = _contents(folders.results)
    code, first = rescore(stop_after=30)
    assert code == 2 and "Run the same command again" in capsys.readouterr().err
    assert _contents(folders.results) == before
    assert extra.exists() and len(list(folders.replies.iterdir())) == 31
    code, rest = rescore()
    assert code == 0 and rest and not set(first) & set(rest)
    assert not extra.exists()


def test_rescore_uses_the_local_cache_first(rescore, folders):
    rescore()
    before = _contents(folders.replies)
    shutil.rmtree(folders.replies)
    assert rescore() == (0, [])
    assert _contents(folders.replies) == before


def test_rescore_refuses_to_clean_the_cache(rescore, folders, capsys):
    extra = _extra_reply(folders)
    same = folders.replies / ".." / "replies"
    assert rescore("--cache", str(same)) == (2, [])
    assert extra.exists() and "--cache" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["agent.json", "attacks.json"])
@pytest.mark.parametrize("problem", ["missing", "another seed"])
def test_rescore_needs_the_saved_results(name, problem, rescore, folders, capsys):
    path = folders.results / name
    if problem == "missing":
        path.unlink()
    else:
        path.write_text(json.dumps(_json(path) | {"seed": 8}), encoding="utf-8")
    assert rescore() == (2, [])
    assert name in capsys.readouterr().err
