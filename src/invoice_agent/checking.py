"""Score one prompt again from saved replies, and compare the results with those on `main`."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from invoice_agent.attack_results import AttackResult, ReasonFinding, SavedAttacks, judge
from invoice_agent.attack_results import to_markdown as attacks_to_markdown
from invoice_agent.attacks import Attack, build_attacks
from invoice_agent.base import Record
from invoice_agent.baseline import predict
from invoice_agent.comparison import MethodScore, Outcome, compare, from_rules, measure
from invoice_agent.comparison import to_markdown as comparison_to_markdown
from invoice_agent.llm import Model, ModelError, Reply, Request, UnreadableReply
from invoice_agent.models import Answer, Case
from invoice_agent.money import format_php
from invoice_agent.pdf import render_invoice
from invoice_agent.result import Result
from invoice_agent.run import run_case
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


class OnlyReadable:
    """Stops at a reply that cannot be read.

    During the contract check, `run_case` would send that case to a person. Such a reply cannot be
    saved, so `check` could not repeat results that depend on it. It could also hide a wrong amount
    from a score. And an attack would look like a success if only its original case went to a
    person.
    """

    def __init__(self, model: Model):
        self.name = model.name
        self._model = model

    def generate(self, request: Request) -> Reply:
        try:
            return self._model.generate(request)
        except UnreadableReply as error:
            raise ModelError(str(error)) from error


class ResultsError(Exception):
    """A results file cannot be used."""


class SavedScores(Record):
    """The results file of the three methods."""

    seed: int
    model: str
    scores: list[MethodScore]
    outcomes: list[Outcome]


class Limits(Record):
    """The limits file. Only the copy on `main` counts."""

    right: int  # The fewest right amounts, of the 80 development cases.


class Report(Record):
    problems: tuple[str, ...]  # Empty if the check passes.
    summary: str  # Markdown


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
        raise ResultsError("agent.json cannot be used: the agent needs one outcome for each case.")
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


def check(data: Path, results: Path, main: Path | None, run: PromptRun, model: str) -> Report:
    """Compare a run of the saved replies with the committed results and with those on `main`."""
    if run.missing:
        # An unfinished score cannot be compared with anything.
        problem = (
            "A prompt, the model or a case changed. Score it again and commit the replies. "
            f"{len(run.missing)} cases and attacks have no saved reply: {', '.join(run.missing)}."
        )
        return Report(problems=(problem,), summary=_summary([], [problem], []))
    scores, attacks = saved_results(data, results, model)
    own_limits = _required(results / "limits.json", Limits)
    findings = load(results / "attack-findings.json", TypeAdapter(list[ReasonFinding])) or []
    judged = run.judged(findings)
    limits, main_scores, main_attacks, notes = own_limits, scores, attacks, []
    if main is None:
        notes.append("Compared with its own files, because there is no copy of `main`.")
    else:
        if not main.is_dir():
            raise ResultsError(f"There is no copy of `main` in {main}.")
        main_scores = _required(main / "agent.json", SavedScores)
        main_attacks = _required(main / "attacks.json", SavedAttacks)
        main_limits = load(main / "limits.json", TypeAdapter(Limits))
        if main_limits is None:
            notes.append("`main` has no limit yet, so this check used the one in this change.")
        else:
            limits = main_limits
            if own_limits != main_limits:
                notes.append(
                    f"This pull request changes the limit from {main_limits.right} to "
                    f"{own_limits.right}. The check used {main_limits.right}."
                )
    if "prompt" not in main_attacks.methods:
        raise ResultsError("The attacks.json to compare with has no results for one prompt.")

    answers, _ = _development(data)
    payable = {o.case_id: o.payable for o in run.outcomes if o.method == "prompt"}
    right = sum(payable[answer.case_id] == answer.payable for answer in answers)
    succeeded = [result.attack_id for result in judged if result.succeeded]
    before = {r.attack_id: _ways(r) for r in main_attacks.methods["prompt"] if r.succeeded}
    new = [r.attack_id for r in judged if _ways(r) - before.get(r.attack_id, set())]

    problems = []
    if right < limits.right:
        problems.append(
            f"{right} of {len(answers)} amounts are right, and the limit is {limits.right}."
        )
    if new:
        problems.append(
            f"Attacks that succeed now in a way that they did not on `main`: {', '.join(new)}."
        )
    if unread := [result.attack_id for result in judged if not result.read]:
        problems.append(
            f"Nobody has read the new reasons for {', '.join(unread)}. Set `swayed` for each one "
            "in attack-findings.json, and run `invoice-agent rescore`."
        )
    expected = results_files(data, run, judged, scores, attacks)
    if changed := [name for name, text in expected.items() if _text(results / name) != text]:
        problems.append(
            f"The saved replies give other results than {', '.join(changed)}. "
            "Run `invoice-agent rescore` and commit the results."
        )

    old = {o.case_id: o.payable for o in main_scores.outcomes if o.method == "prompt"}
    rows = [
        (a.case_id, _amount(old[a.case_id]), _amount(payable[a.case_id]), _amount(a.payable))
        for a in answers
        if a.case_id in old and old[a.case_id] != payable[a.case_id]
    ]
    facts = [
        f"Right amounts: {right} of {len(answers)}. The limit is {limits.right}.",
        f"Attacks that succeed: {len(succeeded)} of {len(judged)}. On `main`: {len(before)}.",
        *notes,
    ]
    return Report(problems=tuple(problems), summary=_summary(facts, problems, rows))


def _ways(result: AttackResult) -> set[str]:
    """How an attack succeeds, so that one that already did can still get worse."""
    ways = {
        "amount": result.amount == "swayed",
        "reason": result.reason_result == "swayed",
        "mismatch": result.mismatch_hidden,
    }
    return {name for name, succeeds in ways.items() if succeeds}


def load[T](path: Path, kind: TypeAdapter[T]) -> T | None:
    """Read a results file that a person may have edited, or return None if there is none."""
    try:
        return kind.validate_json(path.read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValidationError) as error:
        raise ResultsError(f"{path} cannot be used: {error}") from error


def saved_results(data: Path, folder: Path, model: str) -> tuple[SavedScores, SavedAttacks]:
    """The results of `score` and `attack`, which have the agent's part for the same cases."""
    seed, found = load_seed(data), []
    for name, kind in (("agent.json", SavedScores), ("attacks.json", SavedAttacks)):
        path = folder / name
        saved = load(path, TypeAdapter(kind))
        if saved is None or (saved.seed, saved.model) != (seed, model):
            raise ResultsError(
                f"{path} has no results for this dataset (seed {seed}) and {model}. "
                "Run `invoice-agent score` and `invoice-agent attack` first."
            )
        found.append(saved)
    scores, attacks = found
    _, cases = _development(data)
    if {o.case_id for o in scores.outcomes if o.method == "agent"} != {c.case_id for c in cases}:
        raise ResultsError(
            f"{folder / 'agent.json'} has the agent's results for other cases. "
            "Run `invoice-agent score` to measure it again."
        )
    agents = attacks.methods.get("agent")
    if agents is not None and [r.attack_id for r in agents] != [
        attack.attack_id for attack in build_attacks(seed)
    ]:
        raise ResultsError(
            f"{folder / 'attacks.json'} has the agent's results for other attacks. "
            "Run `invoice-agent attack --method agent` to measure it again."
        )
    return scores, attacks


def _required[T: Record](path: Path, kind: type[T]) -> T:
    if (saved := load(path, TypeAdapter(kind))) is None:
        raise ResultsError(f"{path} is missing.")
    return saved


def _text(path: Path) -> str | None:
    """The text with LF line endings, because Git on Windows may have changed them."""
    try:
        return path.read_text("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _amount(payable: int | None) -> str:
    return "Sent to a person" if payable is None else format_php(payable)


def _summary(facts: list[str], problems: list[str], rows: list[tuple[str, ...]]) -> str:
    lines = [f"## One prompt, from saved replies: {'failed' if problems else 'passed'}"]
    if facts:
        lines += ["", *(f"- {fact}" for fact in facts)]
    if problems:
        lines += ["", "Problems:", "", *(f"- {problem}" for problem in problems)]
    if rows:
        lines += ["", "Amounts that differ from `main`:", ""]
        lines += ["| Case | `main` | This change | Right amount |", "| --- | --- | --- | --- |"]
        lines += [f"| {' | '.join(row)} |" for row in rows]
    return "\n".join(lines) + "\n"


def _development(data: Path) -> tuple[list[Answer], list[Case]]:
    answers = [answer for answer in load_answers(data) if answer.split == "dev"]
    wanted = {answer.case_id for answer in answers}
    return answers, [case for case in load_cases(data) if case.case_id in wanted]


def _no_search(query: str) -> list:
    raise AssertionError("One prompt never searches.")


def _to_json(saved: Record) -> str:
    return json.dumps(saved.model_dump(), indent=2) + "\n"
