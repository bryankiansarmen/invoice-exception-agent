"""Read and write the dataset. Cases and answers live in separate folders."""

import shutil
from collections.abc import Iterable
from pathlib import Path

from pydantic import ValidationError

from invoice_agent.base import Record, Split
from invoice_agent.generator import generate
from invoice_agent.models import Answer, Case, CaseRecords
from invoice_agent.pdf import render_invoice

_MANIFEST = "manifest.json"
_CASES = "cases"
_ANSWERS = "answers"


class DatasetError(Exception):
    """The dataset folder cannot be used. The message is written for the user."""


class _Manifest(Record):
    seed: int


def write_dataset(root: Path, seed: int) -> None:
    _check_replaceable(root)
    # Built before anything is deleted, so a failure here leaves the old dataset in place.
    dataset = [
        (case, answer, render_invoice(case.invoice, case.layout)) for case, answer in generate(seed)
    ]
    try:
        root.mkdir(parents=True, exist_ok=True)
        for name in (_CASES, _ANSWERS):
            if (root / name).exists():
                shutil.rmtree(root / name)
        # Written after the old cases are gone, so they are never labelled with the new seed,
        # and before the new ones, so a rerun may replace an interrupted dataset.
        _write_record(root / _MANIFEST, _Manifest(seed=seed))
        (root / _ANSWERS).mkdir()
        # Answers come first, so scoring a half-written dataset reports the missing cases.
        for _, answer, _ in dataset:
            _write_record(root / _ANSWERS / f"{answer.case_id}.json", answer)
        for case, _, pdf in dataset:
            folder = root / _CASES / case.case_id
            folder.mkdir(parents=True)
            _write_record(folder / "case.json", case)
            (folder / "invoice.pdf").write_bytes(pdf)
    except OSError as error:
        raise DatasetError(
            f"Could not write the dataset to {root}: {error}. "
            "Close any open files in that folder and run the command again."
        ) from error


def load_cases(root: Path) -> list[Case]:
    return _load(Case, (root / _CASES).glob("*/case.json"), root)


def load_answers(root: Path) -> list[Answer]:
    return _load(Answer, (root / _ANSWERS).glob("*.json"), root)


def load_case_files(root: Path, case_id: str) -> tuple[CaseRecords, bytes]:
    """The buyer's records and the invoice PDF. The copy of the invoice as data is left out."""
    folder = _case_folder(root, case_id)
    (case,) = _load(Case, [folder / "case.json"], root)
    path = folder / "invoice.pdf"
    try:
        return case.records, path.read_bytes()
    except OSError as error:
        raise _unreadable(path) from error


def load_split(root: Path, case_id: str) -> Split:
    """The only part of an answer that may be read before a case is run."""
    name = _case_folder(root, case_id).name
    (answer,) = _load(Answer, [root / _ANSWERS / f"{name}.json"], root)
    return answer.split


def load_seed(root: Path) -> int:
    (manifest,) = _load(_Manifest, [root / _MANIFEST], root)
    return manifest.seed


def _check_replaceable(root: Path) -> None:
    if not root.exists():
        return
    if not root.is_dir():
        raise DatasetError(f"{root} is a file, not a folder. Choose another folder.")
    if not any(root.iterdir()):
        return
    try:
        _Manifest.model_validate_json((root / _MANIFEST).read_bytes())
    except (OSError, ValidationError) as error:
        raise DatasetError(
            f"{root} has files that this tool did not create, so nothing was changed. "
            "Choose another folder."
        ) from error


def _case_folder(root: Path, case_id: str) -> Path:
    """Looked up among the folders that exist, so an ID can never lead outside the dataset."""
    try:
        folders = {path.name: path for path in (root / _CASES).iterdir()}
    except OSError as error:
        raise _no_dataset(root) from error
    if case_id not in folders:
        raise DatasetError(f"No case called {case_id!r} in {root}. An example is 'case-001'.")
    return folders[case_id]


def _write_record(path: Path, record: Record) -> None:
    path.write_text(record.model_dump_json(indent=2) + "\n", encoding="utf-8", newline="\n")


def _load[R: Record](kind: type[R], paths: Iterable[Path], root: Path) -> list[R]:
    records = []
    for path in sorted(paths):
        try:
            records.append(kind.model_validate_json(path.read_bytes()))
        except FileNotFoundError as error:
            raise _no_dataset(root) from error
        except (OSError, ValidationError) as error:
            raise _unreadable(path) from error
    if not records:
        raise _no_dataset(root)
    return records


def _unreadable(path: Path) -> DatasetError:
    return DatasetError(
        f"Could not read {path}. Run `invoice-agent generate` to rebuild the dataset."
    )


def _no_dataset(root: Path) -> DatasetError:
    return DatasetError(f"No dataset in {root}. Run `invoice-agent generate --out {root}` first.")
