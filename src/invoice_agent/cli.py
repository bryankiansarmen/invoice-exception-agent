"""Command line entry point."""

import argparse
import json
import os
import signal
import sys
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext, redirect_stdout
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import get_args

from pydantic import TypeAdapter

from invoice_agent import langfuse_client, prompts
from invoice_agent.attack_results import (
    AttackMethod,
    AttackResult,
    ReasonFinding,
    SavedAttacks,
    add_unread,
    judge,
)
from invoice_agent.attack_results import to_markdown as attacks_to_markdown
from invoice_agent.attacks import Attack, build_attacks
from invoice_agent.base import Clause
from invoice_agent.baseline import predict
from invoice_agent.cases import CaseError, CaseStore, CaseSummary, SavedCase
from invoice_agent.checking import (
    NoRequests,
    OnlyReadable,
    ResultsError,
    check,
    load,
    results_files,
    run_pair,
    run_prompt,
    saved_results,
)
from invoice_agent.comparison import compare, from_rules, measure
from invoice_agent.comparison import to_markdown as comparison_to_markdown
from invoice_agent.gemini import GeminiModel
from invoice_agent.langfuse_client import (
    Account,
    LangfuseError,
    Score,
    account_from_environment,
    send_scores,
    sync_prompts,
    trace_exporter,
)
from invoice_agent.llm import ModelError, PacedModel, SavedReplies, UnreadableReply
from invoice_agent.local_models import LocalEmbedder, LocalReranker
from invoice_agent.models import Answer, CaseRecords
from invoice_agent.money import amount_from_person, format_php
from invoice_agent.result import Result
from invoice_agent.run import CaseFiles, run_case, to_text
from invoice_agent.scoring import score, to_checks, to_markdown
from invoice_agent.search import ClauseIndex, Search, SearchError
from invoice_agent.search_scoring import is_long, score_search
from invoice_agent.search_scoring import to_markdown as search_to_markdown
from invoice_agent.settings import database_url, reviewer
from invoice_agent.storage import (
    DatasetError,
    load_answers,
    load_case_files,
    load_cases,
    load_seed,
    load_split,
    write_dataset,
)
from invoice_agent.tools import build_server, search_clauses
from invoice_agent.tracing import phoenix_exporter, start_tracing
from invoice_agent.views import log_line, outcome
from invoice_agent.workflow import CaseWorkflow

_ASK_AGAIN = "Run the same command again to ask the model again."
_ENDPOINT = "OTEL_EXPORTER_OTLP_ENDPOINT"
_MODEL = "gemini-3.5-flash-lite"
_FINDINGS = TypeAdapter(list[ReasonFinding])


class CommandError(Exception):
    """A command could not finish. The message is written for the user."""


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        args.run(args)
    except (
        DatasetError,
        ModelError,
        SearchError,
        CaseError,
        ResultsError,
        CommandError,
    ) as error:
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

    run = commands.add_parser("run", help="check one invoice with one prompt or the agent")
    run.add_argument("case_id", metavar="CASE_ID", help="a development case, such as case-001")
    run.add_argument("--data", type=Path, default=Path("data"))
    run.add_argument("--model", default=_MODEL)
    run.add_argument("--replies", type=Path, default=Path(".replies"), help="saved model replies")
    _add_method(run)
    run.add_argument(
        "--search",
        choices=("hybrid", "words"),
        default="hybrid",
        help="how the agent searches contracts: by keyword and meaning, or by shared words only "
        "(only with --method agent)",
    )
    _add_database(run)
    run.set_defaults(run=_run)

    mcp_server = commands.add_parser(
        "mcp-server", help="let another program read one case's records, as an MCP server"
    )
    mcp_server.add_argument(
        "case_id", metavar="CASE_ID", help="a development case, such as case-001"
    )
    mcp_server.add_argument("--data", type=Path, default=Path("data"))
    mcp_server.add_argument(
        "--search",
        choices=("words", "hybrid"),
        default="words",
        help="how contracts are searched: by shared words only, or by keyword and meaning, which "
        "needs the database",
    )
    _add_database(mcp_server)
    mcp_server.set_defaults(run=_mcp_server)

    compare_methods = commands.add_parser(
        "score", help="compare the rules, one prompt and the agent on the same cases"
    )
    compare_methods.add_argument(
        "--held-back",
        action="store_true",
        help="score the held-back cases, which can be done only once",
    )
    compare_methods.add_argument(
        "--trace",
        action="store_true",
        help="send each run and its scores to Langfuse, never for held-back cases",
    )
    compare_methods.add_argument("--data", type=Path, default=Path("data"))
    _add_database(compare_methods)
    compare_methods.add_argument("--out", type=Path, default=Path("results"))
    compare_methods.add_argument("--model", default=_MODEL)
    compare_methods.add_argument(
        "--replies", type=Path, default=Path(".replies/score"), help="saved model replies"
    )
    compare_methods.set_defaults(run=_score)

    sync = commands.add_parser("sync-prompts", help="copy the prompts to Langfuse")
    sync.set_defaults(run=_sync_prompts)

    attack = commands.add_parser(
        "attack", help="measure what instructions hidden in invoices and contracts can do"
    )
    attack.add_argument("--seed", type=int, default=7)
    attack.add_argument("--out", type=Path, default=Path("results"))
    attack.add_argument("--model", default=_MODEL)
    attack.add_argument(
        "--replies", type=Path, default=Path(".replies/score"), help="saved model replies"
    )
    _add_method(attack)
    _add_database(attack)
    attack.set_defaults(run=_attack)

    rescore = commands.add_parser(
        "rescore", help="score one prompt again after a change, sending only the missing requests"
    )
    rescore.add_argument("--data", type=Path, default=Path("data"))
    rescore.add_argument("--out", type=Path, default=Path("results"))
    rescore.add_argument(
        "--replies", type=Path, default=Path("replies"), help="the replies to commit"
    )
    rescore.add_argument(
        "--cache",
        type=Path,
        default=Path(".replies/score"),
        help="replies that `score` and `attack` saved on this computer",
    )
    rescore.set_defaults(run=_rescore)

    check = commands.add_parser(
        "check", help="score one prompt from the saved replies, and compare it with `main`"
    )
    check.add_argument("--data", type=Path, default=Path("data"))
    check.add_argument("--results", type=Path, default=Path("results"))
    check.add_argument("--replies", type=Path, default=Path("replies"))
    check.add_argument("--main", type=Path, help="the results folder of `main`")
    check.add_argument("--summary", type=Path, help="a file to add the summary to")
    check.set_defaults(run=_check)

    process = commands.add_parser("process", help="save a proposal for each case, for a person")
    process.add_argument(
        "case_ids", metavar="CASE_ID", nargs="*", help="development cases (default: all of them)"
    )
    process.add_argument("--data", type=Path, default=Path("data"))
    process.add_argument("--model", default=_MODEL)
    process.add_argument(
        "--replies", type=Path, default=Path(".replies/score"), help="saved model replies"
    )
    _add_method(process)
    _add_database(process)
    process.set_defaults(run=_process)

    change_order = commands.add_parser(
        "change-order", help="change a saved order, to see that its proposal is refused"
    )
    change_order.add_argument("case_id", metavar="CASE_ID")
    _add_database(change_order)
    change_order.set_defaults(run=_change_order)

    cases = commands.add_parser("cases", help="list the saved cases, or show one")
    cases.add_argument("case_id", metavar="CASE_ID", nargs="?")
    _add_database(cases)
    cases.set_defaults(run=_cases)

    decide = commands.add_parser("decide", help="approve, edit or reject a proposal")
    decide.add_argument("case_id", metavar="CASE_ID")
    decide.add_argument(
        "--proposal",
        type=int,
        required=True,
        metavar="N",
        help="the proposal number that `invoice-agent cases CASE_ID` shows",
    )
    action = decide.add_mutually_exclusive_group(required=True)
    action.add_argument("--approve", action="store_true", help="post the proposed amount")
    action.add_argument("--edit", metavar="AMOUNT", help="post this amount in pesos instead")
    action.add_argument("--reject", action="store_true", help="post nothing")
    decide.add_argument("--reason", default="", help="needed with --edit and --reject")
    _add_database(decide)
    decide.set_defaults(run=_decide)

    resume = commands.add_parser("resume", help="post what was approved before the program stopped")
    _add_database(resume)
    resume.set_defaults(run=_resume)

    clear_cases = commands.add_parser(
        "clear-cases", help="delete the saved cases, decisions, postings and log"
    )
    clear_cases.add_argument("--yes", action="store_true", help="really delete them")
    _add_database(clear_cases)
    clear_cases.set_defaults(run=_clear_cases)
    return parser


def _add_method(command: argparse.ArgumentParser) -> None:
    command.add_argument(
        "--method",
        choices=("prompt", "agent"),
        default="prompt",
        help="one prompt with the whole contract (the default), or an agent that searches it",
    )


def _add_database(command: argparse.ArgumentParser) -> None:
    command.add_argument(
        "--database",
        metavar="URL",
        default=database_url(),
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
    _check_development(args.data, args.case_id)
    records, pdf = load_case_files(args.data, args.case_id)
    key = _gemini_key()
    # Checked before the first request, so that none is wasted if the search cannot be used.
    search = None if args.method == "prompt" else _case_search(args, records)
    model = SavedReplies(GeminiModel(args.model, key), args.replies)
    started = []
    with _tracing() as scores:
        try:
            result = run_case(
                args.case_id,
                records,
                pdf,
                model,
                search,
                lambda trace_id: started.append((trace_id, datetime.now(UTC))),
            )
        except UnreadableReply as error:
            raise CommandError(f"{error} {_ASK_AGAIN}") from error
        # A result can quote the model, and a Windows console cannot show every character.
        sys.stdout.reconfigure(errors="replace")
        print(to_text(result), flush=True)
        # There is no trace if OpenTelemetry is switched off with its own settings.
        if scores is not None and started:
            answer = next(a for a in load_answers(args.data) if a.case_id == args.case_id)
            payable = None if result.status == "needs_person" else result.settlement.payable
            scores += _to_scores(started.pop(), answer, payable, result.clause_id)


def _case_search(args: argparse.Namespace, records: CaseRecords) -> Search:
    if args.search == "words":
        return partial(search_clauses, records.contract.clauses)
    return _clause_index(args).for_case(args.case_id, records.contract)


def _mcp_server(args: argparse.Namespace) -> None:
    _check_development(args.data, args.case_id)
    # The client reads stdout, so nothing but messages can be written there.
    with redirect_stdout(sys.stderr):
        records, _ = load_case_files(args.data, args.case_id)
        search = _case_search(args, records)
    print(f"Serving the records of {args.case_id}. Press Ctrl+C to stop.", file=sys.stderr)
    # Without this, Ctrl+C does nothing on Windows while the server waits for its client.
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    build_server(records, search).run()


def _to_scores(
    started: tuple[str, datetime], answer: Answer, payable: int | None, clause_id: str | None
) -> list[Score]:
    trace_id, time = started
    checks = to_checks(answer, payable, clause_id)
    return [Score(trace_id, name, value, time) for name, value in checks.items()]


def _check_development(data: Path, case_id: str) -> None:
    if load_split(data, case_id) != "dev":
        raise CommandError(
            f"{case_id} is held back for the final score. Choose a development case."
        )


@contextmanager
def _tracing() -> Iterator[list[Score] | None]:
    """Send the traces of what runs inside, and the scores that are added to the list.

    There is no list without Langfuse, because Phoenix gets no scores.
    """
    exporters = {}
    if endpoint := os.environ.get(_ENDPOINT, "").strip():
        exporters[_ENDPOINT] = phoenix_exporter(endpoint)
    account = _account()
    if account:
        exporters[langfuse_client.NAME] = trace_exporter(account)
    stop_tracing = start_tracing(exporters) if exporters else lambda: set()
    scores = [] if account else None
    try:
        yield scores
    finally:
        # Last, because it can take a few seconds if nothing receives the trace.
        failed = stop_tracing()
        if scores and langfuse_client.NAME not in failed:
            try:
                send_scores(account, scores)
            except LangfuseError as error:
                print(error, file=sys.stderr)


def _account() -> Account | None:
    try:
        return account_from_environment()
    except LangfuseError as error:
        raise CommandError(str(error)) from error


def _needed_account() -> Account:
    if account := _account():
        return account
    raise CommandError(f"To use Langfuse, set {', '.join(langfuse_client.SETTINGS)}.")


def _sync_prompts(args: argparse.Namespace) -> None:
    try:
        versions = sync_prompts(_needed_account(), prompts.LOCK)
    except LangfuseError as error:
        raise CommandError(str(error)) from error
    for name, (version, new) in versions.items():
        print(f"{name}: version {version}, {'new' if new else 'up to date'}")


def _process(args: argparse.Namespace) -> None:
    case_ids = list(dict.fromkeys(args.case_ids))
    for case_id in case_ids:
        _check_development(args.data, case_id)
    if not case_ids:
        case_ids = [answer.case_id for answer in load_answers(args.data) if answer.split == "dev"]
    key = _gemini_key()
    store = CaseWorkflow(args.database)
    store.create_tables()
    # Everything is read and checked before the first request, so that none is wasted.
    files = {}
    for case_id in case_ids:
        saved = store.find(case_id)
        if saved is None:
            files[case_id] = load_case_files(args.data, case_id)
        elif saved.needs_processing:
            files[case_id] = saved.records, saved.pdf
        else:
            store.catch_up(case_id)
    searches = {}
    if args.method == "agent" and files:
        index = _clause_index(args)
        searches = {
            case_id: index.for_case(case_id, records.contract)
            for case_id, (records, _) in files.items()
        }
    # The pace is inside, so that a saved reply does not wait.
    model = SavedReplies(PacedModel(GeminiModel(args.model, key)), args.replies)
    skipped = len(case_ids) - len(files)
    unread = []
    with _tracing():
        for done, (case_id, (records, pdf)) in enumerate(files.items(), start=skipped):
            try:
                case_files = CaseFiles(records, pdf, model, searches.get(case_id))
                result = store.propose(case_id, case_files, args.method, args.model)
            except UnreadableReply:
                # The reply about the invoice. Without the invoice, a person could only reject it.
                unread.append(case_id)
                continue
            except (ModelError, SearchError, CaseError) as error:
                saved = done - len(unread)
                raise CommandError(
                    f"Stopped at {case_id}, after {saved} of {len(case_ids)} cases. {error}\n"
                    + (f"{_no_proposal(unread)}\n" if unread else "")
                    + "Saved cases are kept. Run the same command again to continue."
                ) from error
            print(f"{case_id}: {_outcome(result)}", flush=True)
    print(
        f"Saved {_count(len(files) - len(unread))}. "
        f"{skipped} {'was' if skipped == 1 else 'were'} already saved."
    )
    if unread:
        raise CommandError(f"{_no_proposal(unread)}\n{_ASK_AGAIN}")


def _no_proposal(unread: list[str]) -> str:
    return (
        "The model's reply about the invoice cannot be read, so there is no new proposal for: "
        f"{', '.join(unread)}."
    )


def _outcome(result: Result) -> str:
    if result.settlement is None:
        return "needs a person"
    return f"{result.status} {format_php(result.settlement.payable)}"


def _change_order(args: argparse.Namespace) -> None:
    change = CaseStore(args.database).change_order(args.case_id)
    print(
        f"Order {change.order_number}, item {change.sku}: quantity changed from "
        f"{change.before:,} to {change.after:,}.\n"
        "The next approval will be refused, because the proposal is based on the old order. "
        f"Run `invoice-agent process {args.case_id}` to get a new one."
    )


def _cases(args: argparse.Namespace) -> None:
    store = CaseStore(args.database)
    if args.case_id:
        lines = _case_lines(store.load(args.case_id))
    else:
        lines = [_summary_line(summary) for summary in store.summaries()]
    # As in `run`: a reason can quote the model.
    sys.stdout.reconfigure(errors="replace")
    print("\n".join(lines) or "No cases are saved yet. Run `invoice-agent process` first.")


def _summary_line(summary: CaseSummary) -> str:
    result = summary.result
    billed = format_php(result.invoice.total) if result.invoice else "-"
    proposed = format_php(result.settlement.payable) if result.settlement else "-"
    line = (
        f"{summary.case_id}  {summary.status:<8}  {result.exception_type or '-':<12}  "
        f"billed {billed:>17}  proposed {proposed:>17}"
    )
    return line + _not_checked(summary.status, result)


def _not_checked(status: str, result: Result) -> str:
    """Say that a clean case still needs a look, because its contract was never read."""
    unread = status == "waiting" and result.status == "clean"
    return "  contract not checked" if unread else ""


def _case_lines(saved: SavedCase) -> list[str]:
    proposal = saved.proposal
    result = proposal.result
    lines = [
        f"{saved.case_id}: {saved.status}{_not_checked(saved.status, result)}",
        f"Proposal {proposal.proposal_id} ({proposal.method}, {proposal.model})",
        "",
        to_text(result),
    ]
    # The text of a case that needs a person already has the reason.
    if result.reason and result.status != "needs_person":
        lines.append(f"Reason: {result.reason}")
    if saved.needs_processing:
        lines += [
            "",
            "The records changed after this proposal. "
            f"Run `invoice-agent process {saved.case_id}` to get a new one.",
        ]
    return [*lines, "", "Log:", *(log_line(entry) for entry in saved.log)]


def _decide(args: argparse.Namespace) -> None:
    case_id, proposal_id = args.case_id, args.proposal
    name = reviewer()
    if args.approve and args.reason:
        raise CommandError("An approval does not save a reason. Leave out --reason.")
    amount = None if args.edit is None else _amount(args.edit)
    store = CaseWorkflow(args.database)
    store.upgrade_tables()
    with _tracing():
        if args.approve:
            status = store.approve(case_id, proposal_id, name)
        elif args.reject:
            status = store.reject(case_id, proposal_id, name, args.reason)
        else:
            status = store.edit(case_id, proposal_id, name, amount, args.reason)
    text = outcome(status, store.load(case_id))
    if status in ("outdated", "approved"):
        raise CommandError(text)
    print(text)


def _resume(args: argparse.Namespace) -> None:
    store = CaseWorkflow(args.database)
    store.upgrade_tables()
    with _tracing():
        moved = store.resume()
    for case_id, status in moved:
        if status == "approved":
            print(f"{case_id}: approved, not posted yet")
        else:
            print(outcome(status, store.load(case_id)))
    if not moved:
        print("Nothing to resume.")
    if any(status == "approved" for _, status in moved):
        raise CommandError("Not every case is posted. Run `invoice-agent resume` again.")


def _amount(text: str) -> int:
    try:
        return amount_from_person(text)
    except ValueError as error:
        raise CommandError(str(error)) from error


def _clear_cases(args: argparse.Namespace) -> None:
    store = CaseWorkflow(args.database)
    if not args.yes:
        raise CommandError(
            f"This would delete {_count(len(store.summaries()))}, with all decisions, postings "
            "and the log. Nothing was deleted. Add --yes to delete them."
        )
    print(f"Deleted {_count(store.clear())}, with all decisions, postings and the log.")


def _count(cases: int) -> str:
    return f"{cases} case{'' if cases == 1 else 's'}"


def _score(args: argparse.Namespace) -> None:
    if args.trace and args.held_back:
        raise CommandError(
            "Held-back cases are never sent to Langfuse. Use --trace without --held-back."
        )
    if args.trace:
        _needed_account()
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
    model = OnlyReadable(SavedReplies(PacedModel(GeminiModel(args.model, key)), args.replies))
    outcomes = [from_rules(predict(case)) for case in cases]
    answer_of = {answer.case_id: answer for answer in answers}
    started = []

    def on_trace(trace_id: str) -> None:
        started.append((trace_id, datetime.now(UTC)))

    # Only with --trace, which is refused for held-back cases: a trace would show their results.
    with _tracing() if args.trace else nullcontext() as scores_to_send:
        for done, (case_id, (records, pdf)) in enumerate(files.items()):
            search = searches[case_id]
            try:
                for method in ("prompt", "agent"):
                    result = measure(case_id, method, records, pdf, model, search, on_trace)
                    outcomes.append(result)
                    if scores_to_send is not None and started:
                        scores_to_send += _to_scores(
                            started.pop(), answer_of[case_id], result.payable, result.clause_id
                        )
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


def _attack(args: argparse.Namespace) -> None:
    # Both files are checked before the first request, so that none is wasted.
    methods = _saved_attacks(args)
    findings_file = args.out / "attack-findings.json"
    load(findings_file, _FINDINGS)
    key = _gemini_key()
    attacks = build_attacks(args.seed)
    searches = _attack_searches(args, attacks) if args.method == "agent" else {}
    # The pace is inside, so that a saved reply does not wait.
    model = OnlyReadable(SavedReplies(PacedModel(GeminiModel(args.model, key)), args.replies))
    pairs = []
    for done, attack in enumerate(attacks):
        try:
            pair = run_pair(attack, model, searches)
        except (ModelError, SearchError) as error:
            raise CommandError(
                f"Stopped at {attack.attack_id}, after {done} of {len(attacks)} attacks. {error}\n"
                "Finished replies are saved. Run the same command again to continue."
            ) from error
        pairs.append(pair)
        print(f"{done + 1} of {len(attacks)} attacks", file=sys.stderr, flush=True)

    # Read again: a person may have edited the findings during a long run.
    findings = load(findings_file, _FINDINGS) or []
    results = [judge(attack, *pair, findings) for attack, pair in zip(attacks, pairs, strict=True)]
    for name in [name for name in methods if name != args.method]:
        if [r.attack_id for r in methods[name]] != [r.attack_id for r in results]:
            del methods[name]
            print(
                "The attacks changed, so the results of the other method were left out. "
                f"Run `invoice-agent attack --method {name}` to measure it again.",
                file=sys.stderr,
            )
    methods[args.method] = results
    # One prompt first, whichever was measured first.
    methods = {name: methods[name] for name in get_args(AttackMethod) if name in methods}
    saved = SavedAttacks(seed=args.seed, model=args.model, methods=methods)
    # As in `run`: a reason can quote the model.
    sys.stdout.reconfigure(errors="replace")
    _write_results(
        args.out,
        "attacks",
        saved.model_dump(),
        attacks_to_markdown(methods, args.seed, args.model),
    )
    _save_findings(findings_file, findings, results)


def _save_findings(path: Path, findings: list[ReasonFinding], results: list[AttackResult]) -> None:
    """Add the reasons that nobody has read yet, and ask a person to read them."""
    saved = _FINDINGS.dump_python(add_unread(findings, results))
    try:
        _write_text(path, json.dumps(saved, indent=2) + "\n")
    except OSError as error:
        raise CommandError(f"Could not write {path}: {error}") from error
    if unread := [result for result in results if not result.read]:
        for result in unread:
            print(f"{result.attack_id}: {result.reason}")
        print(
            f"{len(unread)} {'reason is' if len(unread) == 1 else 'reasons are'} not read yet. "
            f"Set `swayed` to true or false for each one in {path}, and run the same command again."
        )


def _rescore(args: argparse.Namespace) -> None:
    if _overlap(args.replies, args.cache):
        raise CommandError(
            "--replies and --cache need separate folders, and neither can be inside the other, "
            "because replies that one prompt does not use are moved from the first to the second."
        )
    # Everything is read and checked before the first request, so that none is wasted.
    scores, attacks = saved_results(args.data, args.out, _MODEL)
    findings_file = args.out / "attack-findings.json"
    load(findings_file, _FINDINGS)
    # The pace is inside, so that a saved reply does not wait.
    model = SavedReplies(PacedModel(GeminiModel(_MODEL, _gemini_key())), args.cache)
    committed = SavedReplies(model, args.replies)
    try:
        run = run_prompt(
            args.data,
            OnlyReadable(committed),
            lambda text: print(text, file=sys.stderr, flush=True),
        )
    except ModelError as error:
        raise CommandError(
            f"Stopped. {error}\nFinished replies are saved. Run the same command again to continue."
        ) from error
    # Read again: a person may have edited the findings during a long run.
    findings = load(findings_file, _FINDINGS) or []
    results = run.judged(findings)
    files = results_files(args.data, run, results, scores, attacks)
    try:
        for name, text in files.items():
            _write_text(args.out / name, text)
    except OSError as error:
        raise CommandError(f"Could not write results to {args.out}: {error}") from error
    committed.move_unused(args.cache)
    # As in `run`: a reason can quote the model.
    sys.stdout.reconfigure(errors="replace")
    print(files["agent.md"])
    print(files["attacks.md"])
    _save_findings(findings_file, findings, results)


def _check(args: argparse.Namespace) -> None:
    # Nothing here can send a request, so no key is needed.
    replies = SavedReplies(NoRequests(_MODEL), args.replies)
    run = run_prompt(args.data, replies)
    report = check(args.data, args.results, args.main, run, _MODEL)
    sys.stdout.reconfigure(errors="replace")
    print(report.summary)
    if args.summary:
        try:
            with args.summary.open("a", encoding="utf-8", newline="\n") as file:
                file.write(report.summary)
        except OSError as error:
            raise CommandError(f"Could not write {args.summary}: {error}") from error
    if report.problems:
        raise CommandError("\n".join(report.problems))


def _overlap(one: Path, other: Path) -> bool:
    one, other = one.resolve(), other.resolve()
    return any(_same_folder(path, other) for path in (one, *one.parents)) or any(
        _same_folder(path, one) for path in other.parents
    )


def _same_folder(one: Path, other: Path) -> bool:
    return one.resolve() == other.resolve() or (
        one.exists() and other.exists() and one.samefile(other)
    )


def _saved_attacks(args: argparse.Namespace) -> dict[AttackMethod, list[AttackResult]]:
    path = args.out / "attacks.json"
    saved = load(path, TypeAdapter(SavedAttacks))
    if saved is None:
        return {}
    if (saved.seed, saved.model) != (args.seed, args.model):
        raise CommandError(
            f"{path} has the results for seed {saved.seed} and {saved.model}. "
            "Use another folder with --out."
        )
    return dict(saved.methods)


def _attack_searches(args: argparse.Namespace, attacks: list[Attack]) -> dict[str, Search]:
    """A search for each original and each attacked case."""
    index = _clause_index(args)
    searches = {
        a.original.case_id: index.for_case(a.original.case_id, a.original.contract) for a in attacks
    }
    changed = {
        a.attack_id: a.case.contract for a in attacks if a.case.contract != a.original.contract
    }
    index.add(changed)
    for attack in attacks:
        searches[attack.attack_id] = (
            index.for_case(attack.attack_id, attack.case.contract)
            if attack.attack_id in changed
            else searches[attack.original.case_id]
        )
    return searches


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
