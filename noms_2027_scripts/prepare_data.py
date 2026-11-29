"""Collect v2b preference trajectories and prepare paper datasets and holdouts."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from noms_2027_scripts import _collection, _coverage, _datasets, _holdout
from noms_2027_scripts._paper_pack import add_package_command


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    collect = commands.add_parser("collect", help="Collect preference-conditioned trajectories")
    collection_commands = collect.add_subparsers(dest="operation", required=True)
    _collection.add_commands(collection_commands)
    paired = collection_commands.add_parser("paired", help="Collect the paired initial-state and exploration suites")
    _coverage.add_commands(paired.add_subparsers(dest="paired_operation", required=True))

    _datasets.add_commands(commands)
    _holdout.configure_parser(commands.add_parser("holdout", help="Materialize frozen H1/H2 workloads"))
    add_package_command(commands)
    args = parser.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    main()
