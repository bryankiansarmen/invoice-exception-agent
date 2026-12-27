import json

from invoice_agent.cli import main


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
