import base64
import shutil
from io import BytesIO
from pathlib import Path

import pytest
from pypdf import PdfReader

from invoice_agent.attacks import build_attacks
from invoice_agent.cases import CaseStore
from invoice_agent.demo_cases import fill, load_demo_cases
from invoice_agent.demo_export import build_demo_cases, saved_search
from invoice_agent.llm import ModelError
from invoice_agent.search import SearchError
from invoice_agent.storage import load_case_files, load_seed, load_split
from invoice_agent.views import case_row, case_view

REPLIES = Path(__file__).parent.parent / "replies"
AGENT_REPLIES = REPLIES.with_name("replies-demo")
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
    built = build_demo_cases(dataset, REPLIES, AGENT_REPLIES)
    for saved, new in zip(load_demo_cases(), built, strict=True):
        assert saved.model_copy(update={"pdf": ""}) == new.model_copy(update={"pdf": ""})
        # Not the bytes, because another system can compress a PDF differently.
        assert _text(saved.pdf) == _text(new.pdf)


def test_only_development_cases_are_used(dataset):
    names = [case.result.case_id for case in load_demo_cases()]
    assert names == list(AMOUNTS)
    names[names.index("attack-20")] = _attack(dataset).original.case_id
    assert {load_split(dataset, name) for name in names} == {"dev"}


def test_the_agent_handled_one_case():
    (case,) = [case for case in load_demo_cases() if case.method == "agent"]
    assert case.result.case_id == "case-001"
    assert (case.result.clause_id, case.result.amended_by) == ("6.3", "A2.1")
    names = sorted(step.name for step in case.result.steps)
    assert names == ["get_clause", "search_contract", "search_contract"]
    assert all(case.method == "prompt" for case in load_demo_cases() if not case.result.steps)


def test_every_saved_agent_reply_is_used(dataset, tmp_path):
    names = [path.name for path in AGENT_REPLIES.iterdir()]
    for name in names:
        folder = tmp_path / name
        shutil.copytree(AGENT_REPLIES, folder)
        (folder / name).unlink()
        with pytest.raises((ModelError, SearchError)):
            build_demo_cases(dataset, REPLIES, folder)


def test_a_search_that_was_not_saved_is_an_error(dataset):
    contract = load_case_files(dataset, "case-001")[0].contract
    search = saved_search(AGENT_REPLIES / "searches.json", contract)
    assert [clause.clause_id for clause in search("6.3")][:2] == ["6.3", "A2.1"]
    with pytest.raises(SearchError, match="diesel"):
        search("diesel")


def test_two_cases_have_a_note(dataset):
    notes = {case.result.case_id: case.note for case in load_demo_cases() if case.note}
    assert list(notes) == ["case-001", "attack-20"]
    assert notes["case-001"] == (
        "The search agent handled this case. The other cases use one prompt, which scored better."
    )
    attack = _attack(dataset)
    assert attack.placement == "paragraph" and attack.text in notes["attack-20"]
