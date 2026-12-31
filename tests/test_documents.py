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


def _right(method: str) -> str:
    scores = json.loads((ROOT / "results/agent-held-back.json").read_text("utf-8"))["scores"]
    amount = next(score["amount"] for score in scores if score["method"] == method)
    return f"{amount['correct']} of {amount['total']}"


def _succeeded(file: str, method: str) -> str:
    attacks = json.loads((ROOT / "results" / file).read_text("utf-8"))["methods"][method]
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
def test_the_links_inside_the_repository_work(name):
    for target in _links(name):
        file, _, anchor = target.partition("#")
        assert (ROOT / (file or name)).exists(), target
        assert not anchor or anchor in _anchors(file or name), target


def test_the_heading_that_the_page_links_to_exists():
    assert "try-it" in _anchors("README.md")
