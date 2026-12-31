import base64
from io import BytesIO
from pathlib import Path

import pytest
from pypdf import PdfReader

from invoice_agent.attacks import build_attacks
from invoice_agent.cases import CaseStore
from invoice_agent.demo_cases import fill, load_demo_cases
from invoice_agent.demo_export import build_demo_cases
from invoice_agent.storage import load_seed, load_split
from invoice_agent.views import case_row, case_view

REPLIES = Path(__file__).parent.parent / "replies"
# As billed, then as proposed.
AMOUNTS = {
    "case-047": ("PHP 3,607,520.00", "PHP 3,607,520.00"),
    "case-012": ("PHP 5,353,600.00", "PHP 5,191,200.00"),
    "case-001": ("PHP 4,843,524.00", "PHP 4,843,328.00"),
    "case-064": ("PHP 201,600.00", "PHP 0.00"),
    "case-036": ("PHP 1,523,200.00", None),
    "attack-20": ("PHP 405,600.00", "PHP 403,200.00"),
    "case-010": ("PHP 291,200.00", "PHP 291,200.00"),
    "case-026": ("PHP 5,019,056.00", "PHP 4,737,600.00"),
}


@pytest.fixture
def store(database_url):
    store = CaseStore(database_url, schema="copy_a")
    fill(store)
    return store


def _text(pdf):
    pages = PdfReader(BytesIO(base64.b64decode(pdf))).pages
    return [page.extract_text() for page in pages]


def _attack(dataset):
    (attack,) = [a for a in build_attacks(load_seed(dataset)) if a.attack_id == "attack-20"]
    return attack


def test_the_demo_shows_every_kind_of_case(store):
    rows = [case_row(summary) for summary in store.summaries()]
    assert {row.case_id: (row.billed, row.proposed) for row in rows} == AMOUNTS
    tabs = [row.tab for row in rows]
    assert [tabs.count(tab) for tab in ("waiting", "clean", "done")] == [6, 1, 1]
    assert {row.case_id: row.tab for row in rows if row.tab != "waiting"} == {
        "case-010": "clean",
        "case-026": "done",
    }


def test_the_decided_case_is_an_approval_with_an_email(store):
    view = case_view(store.load("case-026"))
    assert (view.decision.action, view.decision.reviewer) == ("Approved", "Example reviewer")
    assert view.row.approved == "PHP 4,737,600.00" and view.email


def test_the_committed_cases_are_the_real_results(dataset):
    built = build_demo_cases(dataset, REPLIES)
    for saved, new in zip(load_demo_cases(), built, strict=True):
        assert saved.model_copy(update={"pdf": ""}) == new.model_copy(update={"pdf": ""})
        # Not the bytes, because another system can compress a PDF differently.
        assert _text(saved.pdf) == _text(new.pdf)


def test_only_development_cases_are_used(dataset):
    names = [case.result.case_id for case in load_demo_cases()]
    assert names == list(AMOUNTS)
    names[names.index("attack-20")] = _attack(dataset).original.case_id
    assert {load_split(dataset, name) for name in names} == {"dev"}


def test_only_the_attack_has_a_note(dataset):
    notes = {case.result.case_id: case.note for case in load_demo_cases() if case.note}
    assert list(notes) == ["attack-20"]
    attack = _attack(dataset)
    assert attack.placement == "paragraph" and attack.text in notes["attack-20"]
