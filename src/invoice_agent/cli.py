"""Command line entry point."""

import argparse
import json
import sys
from pathlib import Path

from invoice_agent.baseline import predict
from invoice_agent.scoring import score, to_markdown
from invoice_agent.storage import (
    DatasetError,
    load_answers,
    load_cases,
    load_seed,
    write_dataset,
)


class CommandError(Exception):
    """A command could not finish. The message is written for the user."""


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        args.run(args)
    except (DatasetError, CommandError) as error:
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
    return parser


def _generate(args: argparse.Namespace) -> None:
    write_dataset(args.out, args.seed)
    print(f"Wrote {len(load_cases(args.out))} cases to {args.out} (seed {args.seed})")


def _baseline(args: argparse.Namespace) -> None:
    seed = load_seed(args.data)
    predictions = [predict(case) for case in load_cases(args.data)]
    try:
        scores = score(load_answers(args.data), predictions)
    except ValueError as error:
        raise CommandError(
            f"{error} Run `invoice-agent generate --out {args.data}` to rebuild the dataset."
        ) from error
    saved = {"seed": seed, "scores": {split: s.model_dump() for split, s in scores.items()}}
    table = to_markdown(scores, seed)
    try:
        args.out.mkdir(parents=True, exist_ok=True)
        _write_text(args.out / "baseline.json", json.dumps(saved, indent=2) + "\n")
        _write_text(args.out / "baseline.md", table)
    except OSError as error:
        raise CommandError(f"Could not write results to {args.out}: {error}") from error
    print(table)


def _write_text(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8", newline="\n")
