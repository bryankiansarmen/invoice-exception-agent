import json
from pathlib import Path

import pytest

from invoice_agent.cli import main
from invoice_agent.generator import generate
from invoice_agent.storage import (
    DatasetError,
    load_answers,
    load_cases,
    load_seed,
    write_dataset,
)


def json_files(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*.json")}


def test_two_runs_write_identical_records(dataset, tmp_path):
    write_dataset(tmp_path / "b", 7)
    first = json_files(dataset)
    assert len(first) == 241
    assert first == json_files(tmp_path / "b")
    assert not any(b"\r" in content for content in first.values())


def test_dataset_round_trips(dataset):
    assert list(zip(load_cases(dataset), load_answers(dataset), strict=True)) == generate(7)
    assert load_seed(dataset) == 7


def test_every_case_has_a_pdf(dataset):
    pdfs = list((dataset / "cases").glob("*/invoice.pdf"))
    assert len(pdfs) == 120
    assert all(p.read_bytes().startswith(b"%PDF") for p in pdfs)


def test_regenerating_removes_old_cases(tmp_path):
    root = tmp_path / "d"
    write_dataset(root, 7)
    (root / "cases" / "case-999").mkdir()
    (root / "notes.txt").write_text("keep")
    write_dataset(root, 8)
    assert len(list((root / "cases").iterdir())) == 120
    assert load_seed(root) == 8
    assert (root / "notes.txt").read_text() == "keep"


def test_a_failed_replacement_keeps_the_old_seed(tmp_path, monkeypatch):
    root = tmp_path / "d"
    write_dataset(root, 7)

    def locked(path):
        raise PermissionError("file in use")

    monkeypatch.setattr("invoice_agent.storage.shutil.rmtree", locked)
    with pytest.raises(DatasetError, match="file in use"):
        write_dataset(root, 8)
    assert load_seed(root) == 7


def test_a_folder_we_did_not_create_is_left_alone(tmp_path):
    (tmp_path / "cases").mkdir()
    (tmp_path / "cases" / "mine.txt").write_text("keep")
    with pytest.raises(DatasetError):
        write_dataset(tmp_path, 7)
    assert (tmp_path / "cases" / "mine.txt").read_text() == "keep"


def test_a_folder_with_someone_elses_manifest_is_left_alone(tmp_path):
    (tmp_path / "manifest.json").write_text('{"name": "my extension", "seed": 7}')
    (tmp_path / "cases").mkdir()
    (tmp_path / "cases" / "mine.txt").write_text("keep")
    with pytest.raises(DatasetError):
        write_dataset(tmp_path, 7)
    assert (tmp_path / "cases" / "mine.txt").read_text() == "keep"


def test_a_file_in_place_of_the_folder_is_refused(tmp_path):
    (tmp_path / "data").write_text("keep")
    with pytest.raises(DatasetError):
        write_dataset(tmp_path / "data", 7)


def test_cases_do_not_contain_answers(dataset):
    for path in (dataset / "cases").rglob("case.json"):
        text = path.read_text(encoding="utf-8")
        assert not any(
            k in text for k in ("exception_type", "payable", "variant", "needs_contract")
        )


def test_loading_a_damaged_record_names_the_file(tmp_path):
    (tmp_path / "answers").mkdir()
    (tmp_path / "answers" / "case-005.json").write_text("{")
    with pytest.raises(DatasetError, match="case-005"):
        load_answers(tmp_path)


def test_a_dataset_from_an_older_version_says_to_generate_again(tmp_path):
    write_dataset(tmp_path / "d", 7)
    path = tmp_path / "d" / "answers" / "case-001.json"
    answer = json.loads(path.read_text(encoding="utf-8"))
    del answer["amendments"]
    path.write_text(json.dumps(answer), encoding="utf-8")
    with pytest.raises(DatasetError, match="invoice-agent generate"):
        load_answers(tmp_path / "d")


def test_generate_command_reports_what_it_wrote(tmp_path, capsys):
    out = tmp_path / "data"
    assert main(["generate", "--seed", "8", "--out", str(out)]) == 0
    assert capsys.readouterr().out.strip() == f"Wrote 120 cases to {out} (seed 8)"


def test_generate_command_explains_a_refused_folder(tmp_path, capsys):
    (tmp_path / "mine.txt").write_text("keep")
    assert main(["generate", "--out", str(tmp_path)]) == 2
    assert str(tmp_path) in capsys.readouterr().err
