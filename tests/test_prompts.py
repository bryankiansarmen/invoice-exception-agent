import json

import pytest
from conftest import LANGFUSE

from invoice_agent import prompts
from invoice_agent.cli import main
from invoice_agent.prompts import SEARCH_CONTRACT, TEXTS, PromptVersion, find_version, text_hash

# Taken before the prompts moved here. Saved replies belong to these exact texts.
BEFORE = {
    "extract-invoice": "7e872f48d61390247827b1383d9d5e2c0f0f2185a9406bde7281a91db9751f3b",
    "read-whole-contract": "5de55ae9724f25544ccb5f1493e47370c7e658bc980cf18f112b04c076cace14",
    "search-contract": "c2be53dbf6016fede2e6104521f71884ab0c7eabbc230555796c7b013efa3b93",
}


def test_moving_the_prompts_changed_nothing():
    assert {name: text_hash(text) for name, text in TEXTS.items()} == BEFORE


def test_a_version_is_found_by_the_exact_text(tmp_path, monkeypatch):
    lock = tmp_path / "prompts.lock.json"
    text = TEXTS["search-contract"]
    lock.write_text(
        f'{{"search-contract": {{"hash": "{text_hash(text)}", "version": 2}}}}', encoding="utf-8"
    )
    monkeypatch.setattr(prompts, "LOCK", lock)
    assert find_version(text) == PromptVersion("search-contract", 2)
    assert find_version(text + " ") is None


@pytest.mark.parametrize("name", TEXTS)
def test_the_committed_lock_file_can_be_read(name):
    version = find_version(TEXTS[name])
    assert version is None or version.name == name


@pytest.fixture
def lock(tmp_path, monkeypatch):
    path = tmp_path / "prompts.lock.json"
    path.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(prompts, "LOCK", path)
    return path


def _created(server):
    sent = [r for r in server.requests if r.method == "POST"]
    server.requests.clear()
    return [json.loads(r.body) for r in sent]


def test_the_first_sync_creates_three_prompts(lock, langfuse_server, capsys):
    assert main(["sync-prompts"]) == 0
    created = _created(langfuse_server)
    assert [body["name"] for body in created] == [
        "extract-invoice",
        "read-whole-contract",
        "search-contract",
    ]
    for body in created:
        assert body["prompt"] == TEXTS[body["name"]]
        assert body["type"] == "text" and body["labels"] == ["production"]
    assert json.loads(lock.read_text("utf-8"))["search-contract"] == {
        "hash": text_hash(SEARCH_CONTRACT),
        "version": 1,
    }
    assert "search-contract: version 1, new" in capsys.readouterr().out


def test_a_second_sync_creates_nothing_and_keeps_the_file(lock, langfuse_server, capsys):
    main(["sync-prompts"])
    before = lock.read_bytes()
    _created(langfuse_server)
    capsys.readouterr()
    assert main(["sync-prompts"]) == 0
    assert _created(langfuse_server) == [] and lock.read_bytes() == before
    assert "search-contract: version 1, up to date" in capsys.readouterr().out


def test_only_the_changed_prompt_gets_a_new_version(lock, langfuse_server, monkeypatch):
    main(["sync-prompts"])
    _created(langfuse_server)
    monkeypatch.setitem(TEXTS, "search-contract", "New text")
    assert main(["sync-prompts"]) == 0
    assert [body["name"] for body in _created(langfuse_server)] == ["search-contract"]
    assert find_version("New text") == PromptVersion("search-contract", 2)
    assert find_version(SEARCH_CONTRACT) is None


@pytest.mark.parametrize("other", [{}, {name: ["Something else"] for name in TEXTS}])
def test_another_project_gets_the_prompts(lock, langfuse_server, other):
    main(["sync-prompts"])
    _created(langfuse_server)
    langfuse_server.prompts = {name: list(texts) for name, texts in other.items()}
    assert main(["sync-prompts"]) == 0
    assert len(_created(langfuse_server)) == 3


def test_a_failure_keeps_the_versions_already_made(lock, langfuse_server, capsys):
    langfuse_server.new_prompts_left = 2
    assert main(["sync-prompts"]) == 2
    error = capsys.readouterr().err
    assert "search-contract" in error and "500" in error and "test-secret" not in error
    assert list(json.loads(lock.read_text("utf-8"))) == ["extract-invoice", "read-whole-contract"]


def test_a_failed_check_creates_nothing(lock, langfuse_server, monkeypatch, capsys):
    main(["sync-prompts"])
    _created(langfuse_server)
    langfuse_server.answers[f"{langfuse_server.PROMPTS}/extract-invoice"] = (401, {})
    assert main(["sync-prompts"]) == 2
    assert _created(langfuse_server) == []
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://127.0.0.1:1")
    assert main(["sync-prompts"]) == 2
    assert "Langfuse" in capsys.readouterr().err


def test_sync_needs_the_settings(lock, capsys):
    assert main(["sync-prompts"]) == 2
    error = capsys.readouterr().err
    assert all(name in error for name in LANGFUSE)


def test_no_prompt_holds_a_langfuse_variable():
    # Langfuse would replace these, so its text would differ from the one that was sent.
    assert not any("{{" in text or "@@@" in text for text in TEXTS.values())
