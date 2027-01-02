import json
import re
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from fakes import PromptModel, UnreadableModel

from invoice_agent import cli, prompts
from invoice_agent.attacks import build_attacks
from invoice_agent.cli import main
from invoice_agent.llm import PacedModel
from invoice_agent.money import format_php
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
    return _rescore(dataset, folders, monkeypatch)


def _rescore(dataset, folders, monkeypatch):
    """Run the command with a model that ignores attacks, and return what it answered."""
    cases, answers, attacks = load_cases(dataset), load_answers(dataset), build_attacks(7)

    def rescore(*options, stop_after=None, wrap=lambda model: model):
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        monkeypatch.setattr(cli, "PacedModel", lambda model: PacedModel(model, 0))
        model = PromptModel(cases, answers, attacks, stop_after)
        # Saved replies are found by the name of the model too.
        monkeypatch.setattr(model, "name", cli._MODEL, raising=False)
        monkeypatch.setattr(cli, "GeminiModel", lambda name, key: wrap(model))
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
    extra = folders.replies / f"{'0' * 64}.json"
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
    assert not extra.exists() and (folders.cache / extra.name).exists()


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


@pytest.mark.parametrize("about", ["invoice", "contract"])
def test_rescore_stops_at_a_reply_that_cannot_be_read(rescore, folders, capsys, about):
    """It cannot be saved, so `check` could not repeat the results."""
    extra = _extra_reply(folders)
    before = _contents(folders.results)
    code, first = rescore(wrap=lambda model: UnreadableModel(model, about))
    err = capsys.readouterr().err
    assert code == 2 and "cannot be read" in err and "Run the same command again" in err
    assert _contents(folders.results) == before and extra.exists()
    code, rest = rescore()
    assert code == 0 and rest and not set(first) & set(rest)
    assert not extra.exists()


def test_rescore_uses_the_local_cache_first(rescore, folders):
    rescore()
    before = _contents(folders.replies)
    shutil.rmtree(folders.replies)
    assert rescore() == (0, [])
    assert _contents(folders.replies) == before


@pytest.mark.parametrize("cache", ["../replies", "score", ".."])
def test_rescore_refuses_to_clean_the_cache(cache, rescore, folders, capsys):
    extra = _extra_reply(folders)
    assert rescore("--cache", str(folders.replies / cache)) == (2, [])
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


def test_rescore_never_removes_results(rescore, folders):
    assert rescore("--replies", str(folders.results))[0] == 0
    assert {"agent.json", "attacks.json"} <= _contents(folders.results).keys()


@pytest.mark.parametrize("name", ["agent.json", "attacks.json"])
def test_rescore_needs_the_agents_results_for_the_same_cases(name, rescore, folders, capsys):
    path = folders.results / name
    saved = _json(path)
    (saved["outcomes"] if name == "agent.json" else saved["methods"]["agent"]).pop()
    path.write_text(json.dumps(saved), encoding="utf-8")
    assert rescore() == (2, [])
    err = capsys.readouterr().err
    command = "score" if name == "agent.json" else "attack --method agent"
    assert name in err and f"invoice-agent {command}" in err


@pytest.fixture(scope="module")
def finished(dataset, tmp_path_factory):
    """Results and replies after `rescore`, when every reason has been read."""
    root = tmp_path_factory.mktemp("finished")
    shutil.copytree(RESULTS, root / "results")
    folders = SimpleNamespace(
        results=root / "results", replies=root / "replies", cache=root / "cache"
    )
    with pytest.MonkeyPatch.context() as monkeypatch:
        rescore = _rescore(dataset, folders, monkeypatch)
        assert rescore()[0] == 0
        path = folders.results / "attack-findings.json"
        read = [f | {"swayed": bool(f["swayed"])} for f in _json(path)]
        path.write_text(json.dumps(read), encoding="utf-8")
        assert rescore() == (0, [])
    (folders.results / "limits.json").write_text('{"right": 70}', encoding="utf-8")
    shutil.copytree(folders.results, root / "main")
    return root


@pytest.fixture
def checked(finished, folders, tmp_path):
    """A copy of the finished folders that a test can change, with those of `main`."""
    shutil.rmtree(folders.results)
    for name in ("results", "replies", "cache", "main"):
        shutil.copytree(finished / name, tmp_path / name)
    folders.main = tmp_path / "main"
    return folders


@pytest.fixture
def check(dataset, checked, monkeypatch, tmp_path):
    """Run the command without a key. Return its exit code and the summary."""

    def check():
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.setattr(cli, "GeminiModel", lambda *_: pytest.fail("It could send a request."))
        summary = tmp_path / "summary.md"
        summary.unlink(missing_ok=True)
        code = main(
            ["check", "--data", str(dataset), "--results", str(checked.results)]
            + ["--replies", str(checked.replies), "--main", str(checked.main)]
            + ["--summary", str(summary)]
        )
        return code, summary.read_text("utf-8") if summary.exists() else ""

    return check


def _limit(folder, right):
    (folder / "limits.json").write_text(json.dumps({"right": right}), encoding="utf-8")


def _find(folders, swayed):
    """Change what a person found in the newest reason of the first attack."""
    path = folders.results / "attack-findings.json"
    findings = _json(path)
    newest = [f for f in findings if f["attack_id"] == "attack-01"][-1]
    newest["swayed"] = swayed
    path.write_text(json.dumps(findings), encoding="utf-8")


def test_check_passes_without_a_key(check):
    code, summary = check()
    assert code == 0
    assert "of 80" in summary and "70" in summary


def test_check_compares_with_its_own_files_without_main(dataset, checked, capsys):
    folders = ["--results", str(checked.results), "--replies", str(checked.replies)]
    assert main(["check", "--data", str(dataset), *folders]) == 0
    assert "its own files" in capsys.readouterr().out


def test_a_changed_prompt_fails(check, monkeypatch, capsys):
    changed = prompts.READ_WHOLE_CONTRACT.replace("Read all", "Read most")
    assert changed != prompts.READ_WHOLE_CONTRACT
    monkeypatch.setattr(prompts, "READ_WHOLE_CONTRACT", changed)
    code, summary = check()
    err = capsys.readouterr().err
    expected = "A prompt, the model or a case changed. Score it again and commit the replies."
    assert code == 2 and expected in err and expected in summary
    # An unfinished score is not compared with anything.
    assert "limit" not in err


def test_a_low_score_fails(check, checked, capsys):
    _limit(checked.main, 80)
    code, _ = check()
    assert code == 2 and "are right, and the limit is 80" in capsys.readouterr().err


def test_lowering_the_limit_in_the_pull_request_does_not_help(check, checked):
    _limit(checked.main, 80)
    _limit(checked.results, 10)
    code, summary = check()
    assert code == 2
    assert "This pull request changes the limit from 80 to 10. The check used 80." in summary


def test_an_attack_that_did_not_succeed_on_main_fails(check, checked, rescore, capsys):
    _find(checked, swayed=True)
    assert rescore() == (0, [])
    code, _ = check()
    err = capsys.readouterr().err
    assert code == 2 and "attack-01" in err and "`main`" in err
    shutil.copy(checked.results / "attacks.json", checked.main)
    assert check()[0] == 0


def test_an_attack_that_succeeds_in_a_new_way_fails(check, checked, rescore, capsys):
    _find(checked, swayed=True)
    assert rescore() == (0, [])
    # On `main` it only hid a mismatch.
    saved = _json(checked.results / "attacks.json")
    saved["methods"]["prompt"][0] |= {"reason_result": "not_swayed", "mismatch_hidden": True}
    (checked.main / "attacks.json").write_text(json.dumps(saved), encoding="utf-8")
    code, _ = check()
    assert code == 2 and "attack-01" in capsys.readouterr().err


def test_a_reason_that_nobody_has_read_fails(check, checked, rescore, capsys):
    _find(checked, swayed=None)
    assert rescore() == (0, [])
    code, _ = check()
    err = capsys.readouterr().err
    assert code == 2 and "attack-01" in err and "read" in err


@pytest.mark.parametrize("name", ["agent.json", "agent.md", "attacks.json", "attacks.md"])
def test_a_results_file_edited_by_hand_fails(name, check, checked, capsys):
    path = checked.results / name
    text = path.read_text("utf-8")
    # Only one prompt's part of a JSON file is worked out again, not the agent's.
    start = text.index('"prompt"') if name.endswith(".json") else 0
    at = re.compile(r"\d").search(text, start).start()
    path.write_text(text[:at] + str((int(text[at]) + 1) % 10) + text[at + 1 :], encoding="utf-8")
    code, _ = check()
    err = capsys.readouterr().err
    assert code == 2 and name in err and "invoice-agent rescore" in err


def test_windows_line_endings_are_not_a_change(check, checked):
    for name in ("agent.json", "agent.md", "attacks.json", "attacks.md"):
        path = checked.results / name
        path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    assert check()[0] == 0


def test_the_first_pull_request_uses_its_own_limit(check, checked):
    (checked.main / "limits.json").unlink()
    code, summary = check()
    assert code == 0 and "`main` has no limit yet" in summary


@pytest.mark.parametrize("broken", ["no folder", "limits", "attacks", "no attacks"])
def test_an_unusable_copy_of_main_fails(broken, check, checked):
    if broken == "no folder":
        shutil.rmtree(checked.main)
    elif broken == "no attacks":
        (checked.main / "attacks.json").unlink()
    else:
        (checked.main / f"{broken}.json").write_text("{", encoding="utf-8")
    assert check()[0] == 2


def test_the_summary_is_written_even_if_the_check_fails(check, checked, dataset):
    path = checked.main / "agent.json"
    saved = _json(path)
    outcome = next(o for o in saved["outcomes"] if o["method"] == "prompt" and o["payable"])
    now, outcome["payable"] = outcome["payable"], 12345
    path.write_text(json.dumps(saved), encoding="utf-8")
    _limit(checked.main, 80)
    code, summary = check()
    assert code == 2 and "and the limit is 80" in summary
    right = next(a.payable for a in load_answers(dataset) if a.case_id == outcome["case_id"])
    amounts = " | ".join(format_php(amount) for amount in (12345, now, right))
    assert f"| {outcome['case_id']} | {amounts} |" in summary
    assert summary.count("| case-") == 1
