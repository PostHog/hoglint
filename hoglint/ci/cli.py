"""The `hoglint ci` subcommands. They need no config and no engine, so they run before a repo is
read, like `hoglint help`."""

from __future__ import annotations

import sys
import argparse
from pathlib import Path

from hoglint.ci.report import run_report

GITHUB = "github"


def add_ci_parser(sub: argparse._SubParsersAction) -> None:
    ci = sub.add_parser("ci", help="CI steps around a check: report its JSON")
    actions = ci.add_subparsers(dest="ci_command", required=True)
    report = actions.add_parser(
        "report",
        help="the JSON of check or compare as annotations on changed lines, a step summary and a log; always exits 0",
    )
    report.add_argument("output", type=Path, help="file with the checker's stdout, the JSON object (`--json`)")
    report.add_argument("--stderr", type=Path, required=True, help="file with the checker's stderr")
    report.add_argument("--status", type=int, required=True, help="the checker's exit code")
    report.add_argument("--base", help="the pull request's base commit, to find the lines it changes")
    report.add_argument("--format", choices=(GITHUB,), default=GITHUB, help="the CI system (default: github)")


def run_ci(args: argparse.Namespace) -> int:
    return run_report(args.output, args.stderr, args.status, args.base, args.repo.resolve(), sys.stdout)
