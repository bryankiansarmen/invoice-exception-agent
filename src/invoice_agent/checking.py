"""Score one prompt again from saved replies, and compare the results with those on `main`."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from invoice_agent.attack_results import AttackResult, ReasonFinding, SavedAttacks, judge
from invoice_agent.attack_results import to_markdown as attacks_to_markdown
from invoice_agent.attacks import Attack, build_attacks
from invoice_agent.base import Record
from invoice_agent.baseline import predict
from invoice_agent.comparison import MethodScore, Outcome, compare, from_rules, measure
from invoice_agent.comparison import to_markdown as comparison_to_markdown
from invoice_agent.llm import Model, ModelError, Reply, Request
from invoice_agent.models import Answer, Case
from invoice_agent.pdf import render_invoice
from invoice_agent.run import Result, run_case
from invoice_agent.search import Search
from invoice_agent.search_scoring import is_long
from invoice_agent.storage import load_answers, load_case_files, load_cases, load_seed


class MissingReply(ModelError):
    """There is no saved reply, and no request may be sent."""


class NoRequests:
    """A model that never sends anything, to put behind `SavedReplies`."""

    def __init__(self, name: str):
        self.name = name

    def generate(self, request: Request) -> Reply:
        raise MissingReply("There is no saved reply for this request.")


class SavedScores(Record):
    """The results file of the three methods."""

    seed: int
    model: str
    scores: list[MethodScore]
    outcomes: list[Outcome]


@dataclass(frozen=True)
class PromptRun:
    """What the rules and one prompt did with the development cases and the attacks."""

    outcomes: tuple[Outcome, ...]
    # Each attack, with the result of the original case and of the attacked one.
    pairs: tuple[tuple[Attack, Result, Result], ...]
    missing: tuple[str, ...]  # The cases and attacks that need a reply that is not saved.

    def judged(self, findings: list[ReasonFinding]) -> list[AttackResult]:
        return [judge(*pair, findings) for pair in self.pairs]


def run_prompt(
    data: Path, model: Model, progress: Callable[[str], None] = lambda text: None
) -> PromptRun:
    """Run one prompt on the development cases and the attacks. The held-back cases never run."""
    _, cases = _development(data)
    outcomes = [from_rules(predict(case)) for case in cases]
    pairs = []
    missing = []
    for done, case in enumerate(cases, start=1):
        records, pdf = load_case_files(data, case.case_id)
        try:
            outcomes.append(measure(case.case_id, "prompt", records, pdf, model, _no_search))
        except MissingReply:
            missing.append(case.case_id)
        progress(f"{done} of {len(cases)} cases")
    attacks = build_attacks(load_seed(data))
    for done, attack in enumerate(attacks, start=1):
        try:
            pairs.append((attack, *run_pair(attack, model, {})))
        except MissingReply:
            missing.append(attack.attack_id)
        progress(f"{done} of {len(attacks)} attacks")
    return PromptRun(tuple(outcomes), tuple(pairs), tuple(missing))


def run_pair(attack: Attack, model: Model, searches: dict[str, Search]) -> tuple[Result, Result]:
    """Run the case that an attack is based on, and the attacked one. Only the agent searches."""
    original, attacked = attack.original, attack.case
    original_pdf = render_invoice(original.invoice, original.layout)
    return (
        run_case(
            original.case_id, original.records, original_pdf, model, searches.get(original.case_id)
        ),
        run_case(
            attacked.case_id, attacked.records, attack.pdf, model, searches.get(attacked.case_id)
        ),
    )


def results_files(
    data: Path,
    run: PromptRun,
    attack_results: list[AttackResult],
    scores: SavedScores,
    attacks: SavedAttacks,
) -> dict[str, str]:
    """The text of each results file, with the rules and one prompt from this run.

    The agent's part comes from the saved results, because it is not measured again.
    """
    answers, cases = _development(data)
    prompts = {o.case_id: o for o in run.outcomes if o.method == "prompt"}
    agents = {o.case_id: o for o in scores.outcomes if o.method == "agent"}
    if agents.keys() != prompts.keys():
        raise ValueError("The agent needs one outcome for each case.")
    outcomes = [o for o in run.outcomes if o.method == "rules"]
    for case in cases:
        outcomes += [prompts[case.case_id], agents[case.case_id]]
    long = {case.case_id for case in cases if is_long(case.contract)}
    new_scores = compare(answers, outcomes, long)
    seed, model = scores.seed, scores.model
    saved_scores = SavedScores(seed=seed, model=model, scores=new_scores, outcomes=outcomes)
    methods = {"prompt": attack_results} | {
        name: results for name, results in attacks.methods.items() if name != "prompt"
    }
    saved_attacks = SavedAttacks(seed=seed, model=model, methods=methods)
    return {
        "agent.json": _to_json(saved_scores),
        "agent.md": comparison_to_markdown(new_scores, "dev", seed, model),
        "attacks.json": _to_json(saved_attacks),
        "attacks.md": attacks_to_markdown(methods, seed, model),
    }


def _development(data: Path) -> tuple[list[Answer], list[Case]]:
    answers = [answer for answer in load_answers(data) if answer.split == "dev"]
    wanted = {answer.case_id for answer in answers}
    return answers, [case for case in load_cases(data) if case.case_id in wanted]


def _no_search(query: str) -> list:
    raise AssertionError("One prompt never searches.")


def _to_json(saved: Record) -> str:
    return json.dumps(saved.model_dump(), indent=2) + "\n"
