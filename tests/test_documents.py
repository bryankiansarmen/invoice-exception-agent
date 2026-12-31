import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
DOCUMENTS = ["README.md", "CASE_STUDY.md"]


def _text(name: str) -> str:
    """The document without its fenced code blocks."""
    text = (ROOT / name).read_text("utf-8")
    return re.sub(r"^ *```.*?^ *```", "", text, flags=re.MULTILINE | re.DOTALL)


def _links(name: str) -> list[str]:
    targets = re.findall(r"\]\(([^)\s]+)\)", _text(name))
    return [target for target in targets if not target.startswith("http")]


def _anchors(name: str) -> set[str]:
    headings = re.findall(r"^#+ +(.+?) *$", _text(name), flags=re.MULTILINE)
    return {re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-") for heading in headings}


def _load(file: str) -> dict:
    return json.loads((ROOT / "results" / file).read_text("utf-8"))


def _score(file: str, method: str) -> dict:
    return next(score for score in _load(file)["scores"] if score["method"] == method)


def _right(method: str) -> str:
    amount = _score("agent-held-back.json", method)["amount"]
    return f"{amount['correct']} of {amount['total']}"


def _succeeded(file: str, method: str) -> str:
    attacks = _load(file)["methods"][method]
    return f"{sum(attack['succeeded'] for attack in attacks)} of {len(attacks)}"


@pytest.mark.parametrize("name", DOCUMENTS)
def test_the_main_table_matches_the_results(name):
    text = _text(name)
    assert f"| Rules only | {_right('rules')} | not tested | not tested |" in text
    for label, method in [("One prompt (default)", "prompt"), ("Agent with search", "agent")]:
        first = _succeeded("attacks-first.json", method)
        after = _succeeded("attacks.json", method)
        assert f"| {label} | {_right(method)} | {first} | {after} |" in text


@pytest.mark.parametrize("name", DOCUMENTS)
def test_the_attack_counts_come_with_their_limits(name):
    text = " ".join(_text(name).split())
    assert "written after seeing these attacks" in text


@pytest.mark.parametrize("file", ["agent-held-back.json", "agent.json"])
def test_the_detailed_tables_match_the_results(file):
    text = _text("README.md")
    for label, method in [("Rules only", "rules"), ("One prompt", "prompt"), ("Agent", "agent")]:
        score = _score(file, method)
        amount, contract = (
            f"{part['correct']}/{part['total']} ({part['correct'] / part['total']:.1%})"
            for part in (score["amount"], score["contract_amount"])
        )
        usage = score["usage"]
        assert (
            f"| {label} | {amount} | {score['wrong_amount']} | {score['sent_to_person']} "
            f"| {contract} | {usage['input_tokens']:,.0f} | {usage['seconds']:.1f} |"
        ) in text


def test_the_sentences_match_the_results():
    readme, study = (" ".join(_text(name).split()) for name in DOCUMENTS)
    limit = _load("limits.json")["right"]
    now = _score("agent.json", "prompt")["amount"]["correct"]
    rules = _score("agent-held-back.json", "rules")["contract_amount"]
    prompt = _score("agent-held-back.json", "prompt")["contract_amount"]
    agent = _score("agent.json", "agent")["amount"]

    assert f"below the limit of {limit}," in readme
    assert f"fewer than {limit} of the 80 amounts are right ({now} are right now)" in readme
    assert f"The normal score is {now} of 80, and the limit is {limit}." in study
    assert (
        f"In the {rules['total']} held-back cases where the contract decides the amount, "
        f"the rules got {rules['correct']} right and one prompt got {prompt['correct']}."
    ) in study
    assert f"On all {agent['total']} development cases, it got {agent['correct']}." in study


def test_the_attacks_described_are_the_ones_that_succeed():
    described = re.findall(r"\(attack (\d+), (agent|one prompt)\)", _text("README.md"))
    methods = _load("attacks.json")["methods"]
    assert {(f"attack-{number}", method) for number, method in described} == {
        (attack["attack_id"], label)
        for label, method in [("agent", "agent"), ("one prompt", "prompt")]
        for attack in methods[method]
        if attack["succeeded"]
    }


@pytest.mark.parametrize("name", DOCUMENTS)
def test_the_links_inside_the_repository_work(name):
    for target in _links(name):
        file, _, anchor = target.partition("#")
        assert (ROOT / (file or name)).exists(), target
        assert not anchor or anchor in _anchors(file or name), target


def test_the_heading_that_the_page_links_to_exists():
    assert "try-it" in _anchors("README.md")
