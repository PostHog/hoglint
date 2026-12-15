"""The `hoglint ci` subcommands. They need no config and no engine, so they run before a repo is
read, like `hoglint help`."""

from __future__ import annotations

import sys
import argparse
from pathlib import Path

from hoglint.ledger.cache import cache_root

GITHUB = "github"


def add_ci_parser(sub: argparse._SubParsersAction) -> None:
    ci = sub.add_parser("ci", help="CI steps around a check: report its JSON, carry the fact databases; see `help ci`")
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
    facts = actions.add_parser("facts", help="stage the fact databases for upload, or install a downloaded archive")
    facts_actions = facts.add_subparsers(dest="facts_command", required=True)
    stage = facts_actions.add_parser("stage", help="copy each fact database into <dir>/facts; exit 1 when none")
    stage.add_argument("staging", type=Path, help="the directory to upload")
    install = facts_actions.add_parser(
        "install", help="check an untrusted zip of a staged directory and install its databases; always exits 0"
    )
    install.add_argument("archive", type=Path, help="the zip, outside the workspace")
    install.add_argument("staging", type=Path, help="an empty directory outside the workspace and the cache root")
    for parser in (stage, install):
        parser.add_argument("--format", choices=(GITHUB,), default=GITHUB, help="the CI system (default: github)")


def run_facts(args: argparse.Namespace) -> int:
    from hoglint.ci.facts import FactCache, FactsCommand  # noqa: PLC0415 - only archive commands need zip support

    command = FactsCommand(FactCache(cache_root(), args.staging), sys.stdout, args.format == GITHUB)
    if args.facts_command == "stage":
        return command.stage()
    try:
        return command.install(args.archive)
    except Exception as error:  # noqa: BLE001 - a failed install costs a cold scan, never the run
        command.warn(f"The Hoglint fact archive is not used ({error}), so Hoglint starts cold")
        return 0


def run_ci(args: argparse.Namespace) -> int:
    if args.ci_command == "report":
        from hoglint.ci.report import run_report  # noqa: PLC0415 - only CI renders annotations

        return run_report(args.output, args.stderr, args.status, args.base, args.repo.resolve(), sys.stdout)
    return run_facts(args)
