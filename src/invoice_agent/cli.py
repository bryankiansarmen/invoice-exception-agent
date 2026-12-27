"""Command line entry point."""

import argparse
import sys
from pathlib import Path

from invoice_agent.storage import DatasetError, load_cases, write_dataset


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        args.run(args)
    except DatasetError as error:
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
    return parser


def _generate(args: argparse.Namespace) -> None:
    write_dataset(args.out, args.seed)
    print(f"Wrote {len(load_cases(args.out))} cases to {args.out} (seed {args.seed})")
