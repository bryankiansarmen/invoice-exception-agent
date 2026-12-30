"""Command line entry point."""

import argparse
import json
import os
import sys
from functools import partial
from pathlib import Path

from invoice_agent.base import Clause
from invoice_agent.baseline import predict
from invoice_agent.comparison import compare, from_rules, measure
from invoice_agent.comparison import to_markdown as comparison_to_markdown
from invoice_agent.gemini import GeminiModel
from invoice_agent.llm import ModelError, PacedModel, SavedReplies
from invoice_agent.local_models import LocalEmbedder, LocalReranker
from invoice_agent.run import run_case, to_text
from invoice_agent.scoring import score, to_markdown
from invoice_agent.search import ClauseIndex, SearchError
from invoice_agent.search_scoring import is_long, score_search
from invoice_agent.search_scoring import to_markdown as search_to_markdown
from invoice_agent.storage import (
    DatasetError,
    load_answers,
    load_case_files,
    load_cases,
    load_seed,
    load_split,
    write_dataset,
)
from invoice_agent.tools import search_clauses
from invoice_agent.tracing import start_tracing

# The database in compose.yaml.
_DATABASE = "postgresql://postgres:postgres@127.0.0.1:5433/postgres"
_MODEL = "gemini-3.5-flash-lite"


class CommandError(Exception):
    """A command could not finish. The message is written for the user."""


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        args.run(args)
    except (DatasetError, ModelError, SearchError, CommandError) as error:
        print(error, file=sys.stderr)
        return 2
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="invoice-agent")
    commands = parser.add_subparsers(required=True, metavar="command")

    generate = commands.add_parser("generate", help="write the labelled dataset")
    generate.add_argument("--seed", type=int, default=7)
    generate.add_argument("--out", type=Path, default=Path("data"))
    generate.set_defaults(run=_generate)

    baseline = commands.add_parser("baseline", help="score the rules-only baseline")
    baseline.add_argument("--data", type=Path, default=Path("data"))
    baseline.add_argument("--out", type=Path, default=Path("results"))
    baseline.set_defaults(run=_baseline)

    index = commands.add_parser("index", help="store the contract clauses for searching")
    index.add_argument("--data", type=Path, default=Path("data"))
    _add_database(index)
    index.set_defaults(run=_index)

    search_score = commands.add_parser("search-score", help="score the contract search")
    search_score.add_argument("--data", type=Path, default=Path("data"))
    _add_database(search_score)
    search_score.add_argument("--out", type=Path, default=Path("results"))
    search_score.set_defaults(run=_search_score)

    run = commands.add_parser("run", help="check one invoice with the agent or one prompt")
    run.add_argument("case_id", metavar="CASE_ID", help="a development case, such as case-001")
    run.add_argument("--data", type=Path, default=Path("data"))
    run.add_argument("--model", default=_MODEL)
    run.add_argument("--replies", type=Path, default=Path(".replies"), help="saved model replies")
    run.add_argument(
        "--method",
        choices=("agent", "prompt"),
        default="agent",
        help="an agent that searches the contract, or one prompt with the whole contract",
    )
    run.add_argument(
        "--search",
        choices=("hybrid", "words"),
        default="hybrid",
        help="how the agent searches contracts: by keyword and meaning, or by shared words only "
        "(no effect with --method prompt)",
    )
    _add_database(run)
    run.set_defaults(run=_run)

    compare_methods = commands.add_parser(
        "score", help="compare the rules, one prompt and the agent on the same cases"
    )
    compare_methods.add_argument(
        "--held-back",
        action="store_true",
        help="score the held-back cases, which can be done only once",
    )
    compare_methods.add_argument("--data", type=Path, default=Path("data"))
    _add_database(compare_methods)
    compare_methods.add_argument("--out", type=Path, default=Path("results"))
    compare_methods.add_argument("--model", default=_MODEL)
    compare_methods.add_argument(
        "--replies", type=Path, default=Path(".replies/score"), help="saved model replies"
    )
    compare_methods.set_defaults(run=_score)
    return parser


def _add_database(command: argparse.ArgumentParser) -> None:
    command.add_argument(
        "--database",
        metavar="URL",
        default=os.environ.get("DATABASE_URL") or _DATABASE,
        help="PostgreSQL with pgvector (default: DATABASE_URL, or the one in compose.yaml)",
    )


def _generate(args: argparse.Namespace) -> None:
    write_dataset(args.out, args.seed)
    print(f"Wrote {len(load_cases(args.out))} cases to {args.out} (seed {args.seed})")


def _baseline(args: argparse.Namespace) -> None:
    seed = load_seed(args.data)
    predictions = [predict(case) for case in load_cases(args.data)]
    try:
        scores = score(load_answers(args.data), predictions)
    except ValueError as error:
        raise _broken_dataset(args.data, error) from error
    saved = {"seed": seed, "scores": {split: s.model_dump() for split, s in scores.items()}}
    _write_results(args.out, "baseline", saved, to_markdown(scores, seed))


def _clause_index(args: argparse.Namespace) -> ClauseIndex:
    return ClauseIndex(args.database, LocalEmbedder(), LocalReranker())


def _index(args: argparse.Namespace) -> None:
    contracts = {case.case_id: case.contract for case in load_cases(args.data)}
    count = _clause_index(args).build(contracts)
    print(f"Stored {count:,} clauses from {len(contracts)} contracts")


def _search_score(args: argparse.Namespace) -> None:
    seed = load_seed(args.data)
    cases = load_cases(args.data)
    contracts = {case.case_id: case.contract for case in cases}
    index = _clause_index(args)
    # An index of another dataset would give a score that means nothing.
    for case_id, contract in contracts.items():
        index.for_case(case_id, contract)

    def search(method: str, case_id: str, query: str) -> list[Clause]:
        if method == "words":
            return search_clauses(contracts[case_id].clauses, query)
        return index.search(case_id, query, mode=method)

    try:
        scores = score_search(cases, load_answers(args.data), search)
    except ValueError as error:
        raise _broken_dataset(args.data, error) from error
    saved = {"seed": seed, "scores": [s.model_dump() for s in scores]}
    _write_results(args.out, "search", saved, search_to_markdown(scores, seed))


def _run(args: argparse.Namespace) -> None:
    if load_split(args.data, args.case_id) != "dev":
        raise CommandError(
            f"{args.case_id} is held back for the final score. Choose a development case."
        )
    records, pdf = load_case_files(args.data, args.case_id)
    key = _gemini_key()
    # Checked before the first request, so that none is wasted if the search cannot be used.
    if args.method == "prompt":
        search = None
    elif args.search == "words":
        search = partial(search_clauses, records.contract.clauses)
    else:
        search = _clause_index(args).for_case(args.case_id, records.contract)
    model = SavedReplies(GeminiModel(args.model, key), args.replies)
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    stop_tracing = start_tracing(endpoint) if endpoint else lambda: None
    try:
        result = run_case(args.case_id, records, pdf, model, search)
        # A result can quote the model, and a Windows console cannot show every character.
        sys.stdout.reconfigure(errors="replace")
        print(to_text(result), flush=True)
    finally:
        stop_tracing()  # Last, because it can take a few seconds if nothing receives the trace.


def _score(args: argparse.Namespace) -> None:
    seed = load_seed(args.data)
    split = "held_back" if args.held_back else "dev"
    if args.held_back:
        _check_held_back(args.out, seed, args.model)
    key = _gemini_key()
    answers = [answer for answer in load_answers(args.data) if answer.split == split]
    wanted = {answer.case_id for answer in answers}
    cases = [case for case in load_cases(args.data) if case.case_id in wanted]
    # Everything is read and checked before the first request, so that none is wasted.
    files = {case.case_id: load_case_files(args.data, case.case_id) for case in cases}
    index = _clause_index(args)
    searches = {
        case_id: index.for_case(case_id, records.contract)
        for case_id, (records, _) in files.items()
    }
    # The pace is inside, so that a saved reply does not wait.
    model = SavedReplies(PacedModel(GeminiModel(args.model, key)), args.replies)
    outcomes = [from_rules(predict(case)) for case in cases]
    # No tracing here, because a trace would show the results of held-back cases.
    for done, (case_id, (records, pdf)) in enumerate(files.items()):
        try:
            for method in ("prompt", "agent"):
                outcomes.append(measure(case_id, method, records, pdf, model, searches[case_id]))
        except (ModelError, SearchError) as error:
            raise CommandError(
                f"Stopped at {case_id}, after {done} of {len(cases)} cases. {error}\n"
                "Finished replies are saved. Run the same command again to continue."
            ) from error
        print(f"{done + 1} of {len(cases)} cases", file=sys.stderr, flush=True)
    long = {case_id for case_id, (records, _) in files.items() if is_long(records.contract)}
    try:
        scores = compare(answers, outcomes, long)
    except ValueError as error:
        raise _broken_dataset(args.data, error) from error
    saved = {"seed": seed, "model": args.model, "scores": [s.model_dump() for s in scores]}
    if not args.held_back:
        saved["outcomes"] = [outcome.model_dump() for outcome in outcomes]
    name = "agent-held-back" if args.held_back else "agent"
    _write_results(args.out, name, saved, comparison_to_markdown(scores, split, seed, args.model))


def _check_held_back(out: Path, seed: int, model: str) -> None:
    """The held-back cases are for one final score, after the development score."""
    if any((out / f"agent-held-back.{kind}").exists() for kind in ("json", "md")):
        raise CommandError(
            f"The held-back cases can be scored only once, and {out} already has that score."
        )
    try:
        saved = json.loads((out / "agent.json").read_text(encoding="utf-8"))
        ready = (saved["seed"], saved["model"]) == (seed, model)
    except (OSError, ValueError, KeyError, TypeError):
        ready = False
    if not ready:
        raise CommandError(
            f"{out} has no development score for this dataset (seed {seed}) and {model}. "
            "Run `invoice-agent score` first."
        )


def _gemini_key() -> str:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise CommandError("Set GEMINI_API_KEY to a Gemini API key first. The README explains how.")
    return key


def _broken_dataset(root: Path, error: ValueError) -> CommandError:
    return CommandError(
        f"{error} Run `invoice-agent generate --out {root}` to rebuild the dataset."
    )


def _write_results(out: Path, name: str, saved: dict, table: str) -> None:
    try:
        out.mkdir(parents=True, exist_ok=True)
        _write_text(out / f"{name}.json", json.dumps(saved, indent=2) + "\n")
        _write_text(out / f"{name}.md", table)
    except OSError as error:
        raise CommandError(f"Could not write results to {out}: {error}") from error
    print(table)


def _write_text(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8", newline="\n")
