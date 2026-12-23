"""What `check` prints and its exit code, read from a run summary.

The hook's view leads with a verdict and the new findings counted per rule, then the guard line,
then each problem that is not a finding with its fix, then the first finding of each rule in full
(its headline, its place, why the rule exists, the ways out and their safety), then a few more
headlines, and names the commands for the rest. A harness can cut hook output to a short preview,
so what a reader must see comes first and the whole stays under `CAP` characters. The full view
(`--all`) prints every row, and `--rule` the rows of one rule.
"""

from __future__ import annotations

import sys
import json
import datetime
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hoglint.config.model import Config, RuleSpec
from hoglint.labels import ProviderRunner
from hoglint.ledger.equality import LineDiff
from hoglint.ledger.file import LineChange, LineKey, change_row, is_level_line, render_key
from hoglint.ledger.obligations import BLOCKING, Attribution, Labels
from hoglint.ledger.records import FindingRecord, IncompleteRecord, touches
from hoglint.ledger.removals import HIT_TITLES, HIT_WAYS, MISSING_TITLE, RemovalHit, RemovalResult
from hoglint.ledger.scan import ScanSummary
from hoglint.model import FindingStatus, IncompleteCause, IncompleteKind
from hoglint.native.labels import ModuleOwners
from hoglint.output import FORMAT, VERDICTS, dumps, ways_json
from hoglint.plugins import REGISTRY, RunFiles
from hoglint.rules.page import SAFETY_LABELS, way_lines

if TYPE_CHECKING:
    # lines.py builds on this module.
    from hoglint.lines import StagedLines

# The causes `RunResult.blocking_incomplete` reads. Keep the two equal, or check and compare exit differently.
BLOCKING_CAUSES = frozenset({IncompleteCause.INTRODUCED, IncompleteCause.EXTRACTOR})
# The causes `blocking_unknowns` gives when a baseline labels the unknowns; without one it gives
# `BLOCKING_CAUSES`.
BLOCKING_LABELS = frozenset({label.value for label in BLOCKING} | {IncompleteCause.EXTRACTOR.value})
# The labels the tally of attributed unknowns names also at zero: those every baseline can give.
TALLIED_AT_ZERO = frozenset({Attribution.INTRODUCED, Attribution.AMBIGUOUS})
# Why a blocking unknown blocks, by each cause `blocking_unknowns` can give. The unattributed
# `IncompleteCause.INTRODUCED` has the same value as `Attribution.INTRODUCED`.
CAUSE_WHY = {
    Attribution.INTRODUCED.value: "This commit adds code that hoglint cannot judge, so the commit cannot pass.",
    Attribution.AMBIGUOUS.value: "hoglint cannot tell if this commit added this unknown, so the commit cannot pass.",
    Attribution.EXPOSED.value: (
        "The base commit has this unknown too under this commit's hoglint and policy: the change to hoglint or"
        " the policy exposes it, so the commit cannot pass."
    ),
    IncompleteCause.EXTRACTOR.value: (
        "A part of hoglint failed on this code, so hoglint cannot judge it. The fault is in hoglint, not in the code."
    ),
}
# Why a file hoglint cannot read blocks. It carries the extractor cause, but the fault is in the
# file: a link that leads nowhere, or bytes that cannot be read, so `CAUSE_WHY` does not fit it.
UNREADABLE_WHY = (
    "hoglint cannot read this file: it does not decode or parse as Python, it is a link that leads nowhere "
    "or out of the repository, or it cannot be read. The fault is in the file, not in hoglint."
)
# The line that leaves the names of every module unread, printed once under the verdict: the rows it
# causes sit in other files and cannot name it.
UNREAD_MODULES = (
    "{place}: hoglint cannot tell which modules this line changes, so it trusts no module's names, and unknowns "
    "and lost levels in other files can come from it{others}. Name the module with a string literal, or pass the "
    'module on only in a function or an `if __name__ == "__main__":` block; if neither fits, stop and tell the person.'
)
# The most the hook's view prints, under a harness's cap on hook output. Problems stop at
# `PROBLEMS_BUDGET`, so a first finding starts in a harness's short preview; findings stop where
# the closing lines still fit.
CAP = 8000
PROBLEMS_BUDGET = 1800
TAIL = 1000
FINDINGS_BUDGET = CAP - TAIL
FIRST_RULES = 6
MORE_HEADLINES = 4
ROWS_SHOWN = 5
GROUPS_SHOWN = 10
NOTES_SHOWN = 3
PAGE = "What the hook checks and what to do: hoglint help hook."
SHRINK = "run `{program} ledger shrink`, then stage {ledger}. It removes stale lines and never adds one."
# A group that loses a level is its owners' call, so `ledger shrink` keeps a level line unless a
# person passes `--drop-levels`.
LOSE_LEVEL = (
    "stop and tell the person. A person decides: fix the code so the group passes the level again, "
    "or let the group lose the level with `{program} ledger shrink --drop-levels`, then stage {ledger}."
)
RECORD_REMOVALS = (
    "run `{program} check --write-ledger`, then stage {ledger}. It adds the removal records and never drops one. "
    "On a branch whose commits already removed the use, add `--base <the branch's base>`."
)
CLAIM_NOTE = "No ledger line or exception accepts a failed claim."
NO_NEW_PROBLEMS = "hoglint: no new problems."
CONFLICT_WAY = "take master's {ledger}, then run `{program} check --write-ledger`, then stage {ledger}."
WRITE_MOVES = (
    "run `{program} check --write-ledger`, then stage {ledger}. It records the new places and removes stale lines. "
    "It refuses new debt."
)

# What a reader of a blocking unknown does, by its kind: (title, ways).
KIND_WORDS: dict[IncompleteKind, tuple[str, list[tuple[str, str]]]] = {
    IncompleteKind.UNRESOLVED: (
        "names something that hoglint cannot find",
        [
            ("safe", "If the name is wrong, correct it."),
            ("person", "If the name is right, stop and tell the person. The config declares external packages."),
        ],
    ),
    IncompleteKind.NOT_MODELLED: (
        "goes through a value that hoglint does not follow (a computed name, a variable or a call)",
        [
            ("safe", "If the set of names is fixed, write each name out."),
            (
                "person",
                "If the code must compute the name, stop and tell the person. The config declares such patterns.",
            ),
        ],
    ),
    IncompleteKind.UNKNOWN_LABEL: (
        "reads a value that the config does not set",
        [
            ("care", "Put the code where the config gives it its labels, as the code next to it."),
            ("person", "If the code belongs where it is, stop and tell the person. The config must set the value."),
        ],
    ),
    IncompleteKind.PRODUCER_FAILED: (
        "has no facts, because a part of hoglint failed",
        [("person", "Stop and tell the person. CI runs the full check.")],
    ),
    IncompleteKind.UNREADABLE: (
        "has no facts, because hoglint cannot read the file",
        [
            ("safe", "If the file does not parse, fix it where the message says."),
            ("care", "If the file is a link, point it at a file in the repository, or remove the link."),
            (
                "person",
                "If the file is broken on purpose, or you did not add or change it, stop and tell the person. "
                "The config's `[discovery] exclude` keeps a file out.",
            ),
        ],
    ),
    IncompleteKind.STALE_NAME: (
        "is named by the config, and the tree no longer has it",
        [("person", "Stop and tell the person. The config must change with the code that moved or removed the name.")],
    ),
    IncompleteKind.UNDECLARED_REGISTRY: (
        "calls a registry loader with a name that no registry of the config declares",
        [
            ("safe", "If the name is wrong, correct it."),
            ("person", "If the name is right, stop and tell the person. The config needs a [registries.<name>] entry."),
        ],
    ),
}


def plural(count: int, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


def pronoun(count: int) -> str:
    """The word for `count` things after a verb: "it" for one, else "them"."""
    return "it" if count == 1 else "them"


def problem_count(count: int, after_findings: bool) -> str:
    """A count of problems, after a count of findings ("2 other problems") or alone ("2 problems")."""
    return plural(count, "other problem" if after_findings else "problem")


def key_json(key: LineKey) -> dict[str, Any]:
    rule, identity = key
    return {"rule": rule, "identity": list(identity)}


def diff_json(diff: LineDiff) -> dict[str, Any]:
    return {**key_json(diff.key), "recorded": diff.recorded, "scanned": diff.scanned}


def unknown_data(item: IncompleteRecord, cause: str) -> dict[str, Any]:
    """An unknown as data, without what the report decides of it (whether it blocks)."""
    return {
        "rule": item.rule,
        "key": item.key,
        "kind": item.kind.value,
        "cause": cause,
        "reason": item.reason,
        "path": item.path or None,
        "line": item.line or None,
        "subjects": list(item.subjects),
    }


@dataclass(frozen=True, slots=True)
class Attributed:
    """Incomplete items labelled against a baseline summary; `against` names the baseline, and
    `ref` the commit alone, without where its scan came from (empty: `against` is no more)."""

    labels: Labels
    against: str
    ref: str = ""

    @property
    def blocking(self) -> bool:
        return any(label in BLOCKING for items in self.labels.values() for label in items)

    def causes(self, items: list[IncompleteRecord]) -> list[str]:
        """Each item's owner: a producer failure stays an extractor item, the rest take their label."""
        left = {key: list(labels) for key, labels in self.labels.items()}
        out = []
        for item in items:
            labels = left.get(((item.rule, item.key, item.reason), item.mark), [])
            if item.cause is not IncompleteCause.INHERITED or not labels:
                out.append(item.cause.value)
                continue
            out.append(labels.pop(0).value)
        return out


@dataclass(frozen=True, slots=True)
class Problem:
    """Something other than a finding that blocks: a title that stands alone, and what prints
    under it. `kind` names it in the JSON. `rows` are every row, which the hook's view cuts at
    `shown` (None: never cut); `items` are the same rows as data, when a row has parts. Then the
    cause (`why`), the ways out as (safety, text), the rule `explain` pages (`see`), and plain
    lines (`notes`)."""

    kind: str
    title: str
    rows: tuple[str, ...] = ()
    items: tuple[dict[str, Any], ...] = ()
    why: str = ""
    ways: tuple[tuple[str, str], ...] = ()
    see: str = ""
    notes: tuple[str, ...] = ()
    shown: int | None = ROWS_SHOWN


@dataclass(frozen=True, slots=True)
class View:
    """Which rows a report prints: the hook's view, every row (`all`), or the rows of one `rule`.
    `rerun` is the command that printed it, which the output names for more rows. `program` is
    the command a reader runs for a hint. `staged` is the line scope of `check --index --lines`
    (lines.py), read once the staged tree is written. `json`: one JSON object of every row
    instead of the text (output.py). `json_out`: the text as usual, with JSON in a file.
    For a line report, `hook_file` selects the compact projection for that file."""

    rerun: str = "hoglint check"
    all: bool = False
    rule: str = ""
    program: str = "hoglint"
    staged: StagedLines | None = None
    json: bool = False
    json_out: Path | None = None
    hook_file: bool = False
    # Whether the text names the line that leaves every module unread (`UNREAD_MODULES`): compare
    # prints it above its own sections, so its head check does not.
    origin: bool = True
    # What the hook's check chose (hoglint/focused/check.py): `lines.focus` in a line report's JSON.
    focus: Mapping[str, Any] | None = None

    def publish(self, data: Callable[[], dict[str, Any]], text: Callable[[], str] | None = None) -> None:
        """Prints a report: its JSON object with `--json`, else its text, and with `--json-out` also
        writes the object to that file. With no `text`, the run already wrote it to stderr. Each is
        built only when it is printed. The file is UTF-8 whatever the locale. A file that cannot be
        written or encoded costs one line on stderr and never changes the exit code: a reader of the
        file does not decide the verdict."""
        if self.json:
            sys.stdout.write(dumps(data()))
            return
        if text is not None:
            sys.stdout.write(text())
        if self.json_out is None:
            return
        try:
            self.json_out.write_text(dumps(data()), encoding="utf-8")
        except OSError as error:
            sys.stderr.write(
                f"hoglint: could not write the JSON report to {self.json_out}: {error.strerror or error}\n"
            )
        except ValueError as error:  # UnicodeError is a ValueError
            sys.stderr.write(f"hoglint: could not write the JSON report to {self.json_out}: {error}\n")


# The view of a report no command line asked for: the hook's, as `check` names itself.
HOOK_VIEW = View()


@dataclass(frozen=True, slots=True)
class Policy:
    """What the report reads of the config: each rule's words, and the files the guard line names."""

    rules: dict[str, RuleSpec]
    ledger: str
    exceptions: str
    config: str
    # The levels whose claim is an input list a person keeps, so a file it leaves out is added there.
    claims_in_lists: frozenset[str] = frozenset()

    @staticmethod
    def of(config: Config, config_file: str) -> Policy:
        in_lists = frozenset(
            name
            for name, level in config.levels.items()
            if getattr(REGISTRY.coverage_adapters.get(str(level.claim_option("adapter"))), "adds_paths", False)
        )
        return Policy(dict(config.rules), config.ledger.file, config.ledger.exceptions, config_file, in_lists)


class ReadTimeOwners(ModuleOwners):
    """A finding's owners, looked up when it is rendered, from the owners files under `root`.
    Summaries never store owners (D12), so an owners file edit needs no new summary."""

    def __init__(self, config: Config, modules: Mapping[str, str], files: RunFiles) -> None:
        super().__init__(config, modules, lambda: ProviderRunner(config.providers.values(), files))


class CheckReport:
    """What `check` prints and its exit code, read from a run summary: the one a live run makes,
    or the stored one that stands in for the run. Owners and the day are read when it renders."""

    def __init__(
        self,
        summary: ScanSummary,
        owners: ReadTimeOwners,
        today: datetime.date,
        policy: Policy,
        view: View,
        touched: set[str] | None = None,
        attributed: Attributed | None = None,
        grown: list[LineChange] | None = None,
        moved: frozenset[LineKey] = frozenset(),
        removals: RemovalResult | None = None,
    ) -> None:
        """`moved` names the scan's lines that only changed place against HEAD's ledger: a new
        finding on one of them asks for the ledger to be written, not for a fix. `removals` is
        what the removal records and clean packages say of the commit."""
        self.summary = summary
        self.owners = owners
        self.today = today
        self.policy = policy
        self.rerun = view.rerun
        self.program = view.program
        self.touched = touched
        self.attributed = attributed
        self.grown = grown or []
        self.moved = moved
        self.removals = removals
        self.show_all = view.all or bool(view.rule) or touched is not None
        self.rule = view.rule
        self.show_origin = view.origin

    # ── rows ──

    def keep(self, finding: FindingRecord) -> bool:
        if self.touched is None:
            return True
        return touches(self.touched, (witness.path for witness in finding.witnesses), finding.subjects)

    def new(self) -> list[FindingRecord]:
        return [f for f in self.summary.findings.with_status(FindingStatus.NEW) if self.keep(f)]

    def required_findings(self) -> list[FindingRecord]:
        return [f for f in self.new() if f.rule not in self.summary.advisory]

    def violations(self) -> list[FindingRecord]:
        return [f for f in self.required_findings() if f.key not in self.moved]

    def moved_findings(self) -> list[FindingRecord]:
        return [f for f in self.required_findings() if f.key in self.moved]

    def advisory(self) -> list[FindingRecord]:
        return [f for f in self.new() if f.rule in self.summary.advisory]

    def causes(self) -> list[str]:
        items = self.summary.incomplete
        if self.attributed is None:
            return [item.cause.value for item in items]
        return self.attributed.causes(items)

    def unknowns(self) -> list[tuple[IncompleteRecord, str]]:
        """Each incomplete item with its cause."""
        return list(zip(self.summary.incomplete, self.causes(), strict=True))

    def blocking_causes(self) -> frozenset[str]:
        if self.attributed is None:
            return frozenset(cause.value for cause in BLOCKING_CAUSES)
        return BLOCKING_LABELS

    def blocking_unknowns(self) -> list[tuple[IncompleteRecord, str]]:
        blocking = self.blocking_causes()
        return [(item, cause) for item, cause in self.unknowns() if cause in blocking]

    # ── exit code ──

    def exit_code(self) -> int:
        """`check` without `--changed`: 2 for a blocking incomplete result, 1 when the run failed."""
        summary = self.summary
        if self.attributed is not None and self.attributed.blocking:
            return 2
        if any(item.cause in BLOCKING_CAUSES for item in summary.incomplete):
            return 2
        unequal = summary.equality is not None and not summary.equality.equal
        exceptions_failed = summary.exceptions.stale or summary.exceptions.problems
        claims_failed = summary.failed_claims() or summary.claim_errors
        failed = self.violations() or unequal or exceptions_failed or claims_failed or self.grown
        removed = self.removals is not None and self.removals.failed
        return 1 if failed or removed else 0

    # ── words ──

    def headline(self, finding: FindingRecord) -> str:
        shown = finding.shown
        if shown is None:
            raise ValueError(f"the summary keeps no message for {finding.rule} {' '.join(finding.identity)}")
        return f"{finding.rule}: {shown.message}"

    @property
    def display_owners(self) -> ModuleOwners:
        return self.owners

    def place(self, finding: FindingRecord) -> list[str]:
        shown = finding.shown
        site = f"{shown.path}:{shown.line}" if shown is not None and shown.path else ""
        owners = self.display_owners.of_module(finding.owner)
        if not site and not owners:
            return []
        listed = f"  [{', '.join(owners)}]" if owners else ""
        return [f"  at {site or '(no line)'}{listed}"]

    def finding_block(self, finding: FindingRecord, full: bool) -> list[str]:
        """A finding's headline and place; with `full`, its rule's why and ways out too."""
        out = [self.headline(finding), *self.place(finding)]
        if not full:
            return out
        if finding.unknown:
            out.append("  note: hoglint cannot tell part of this case. If a name in it is wrong, correct the name.")
        spec = self.policy.rules.get(finding.rule)
        if spec is not None:
            out.extend(f"  {line}" for line in way_lines(spec))
        out.append(f"  see: {self.program} explain {finding.rule}")
        return out

    def unknown_line(self, item: IncompleteRecord, cause: str) -> str:
        place = item.place()
        at = f" {place}:" if place else ""
        return f"  {item.rule} [{cause}, {item.kind.value}]{at} {item.reason}"

    def guard(self, violations: list[FindingRecord]) -> str:
        """What to do and what not to do. A problem's fix can be a hoglint command that writes the
        ledger, so the ledger is not edited by hand."""
        policy = self.policy
        lead = "Fix each finding" if violations else "Do what each problem below says"
        return (
            f"{lead}, or stop and tell the person. Do not hand-edit {policy.ledger}, {policy.exceptions}, "
            f"{policy.config} or a preset to make this check pass."
        )

    # ── problems that are not findings ──

    def cut(self, rows: list[str], shown: int) -> list[str]:
        """The first `shown` rows in the hook's view and a line that counts the rest; every row in the full view."""
        rows = [row.replace("\t", " ") for row in rows]
        if self.show_all or len(rows) <= shown:
            return rows
        return [*rows[:shown], f"and {len(rows) - shown} more: {self.rerun} --all"]

    def problem_lines(self, problem: Problem) -> list[str]:
        """A problem as the text prints it: its title, then its rows, cause, ways out, `explain`
        hint and notes, indented."""
        rows = list(problem.rows) if problem.shown is None else self.cut(list(problem.rows), problem.shown)
        lines = [*rows, *([f"why: {problem.why}"] if problem.why else [])]
        lines.extend(f"{SAFETY_LABELS[safety]}: {text}" for safety, text in problem.ways)
        if problem.see:
            lines.append(f"see: {self.program} explain {problem.see}")
        lines.extend(problem.notes)
        return [problem.title, *(f"  {line}" for line in lines)]

    def unknown_problems(self, unknowns: list[tuple[IncompleteRecord, str]] | None = None) -> list[Problem]:
        """One problem per rule, kind and cause of the blocking unknowns (or of `unknowns`), a row
        per place: the ways out are the same for each place of a kind."""
        groups: dict[tuple[str, IncompleteKind, str], list[IncompleteRecord]] = {}
        for item, cause in self.blocking_unknowns() if unknowns is None else unknowns:
            groups.setdefault((item.rule, item.kind, cause), []).append(item)
        out = []
        for (rule, kind, cause), items in groups.items():
            title, ways = KIND_WORDS[kind]
            subject = "this place" if len(items) == 1 else f"each of these {len(items)} places"
            out.append(
                Problem(
                    "unknowns",
                    f"{rule}: {subject} {title}.",
                    rows=tuple(f"at {item.place() or item.key}: {item.reason}" for item in items),
                    items=tuple(unknown_data(item, cause) for item in items),
                    why=UNREADABLE_WHY if kind is IncompleteKind.UNREADABLE else CAUSE_WHY[cause],
                    ways=tuple(ways),
                    see=rule if rule in self.policy.rules else "",
                )
            )
        return out

    def unread_modules(self) -> dict[str, Any] | None:
        """The line that leaves the names of every module unread, the first by path and line when
        there are several; None when the run reports nothing such a line causes: a blocking value
        hoglint does not follow, or a group that loses a level."""
        origins = self.summary.poison_origins
        if not origins:
            return None
        unread = any(item.kind is IncompleteKind.NOT_MODELLED for item, _ in self.blocking_unknowns())
        if not unread and not self.lost_levels():
            return None
        path, line = origins[0]
        others = len(origins) - 1
        more = f" or from {plural(others, 'other line')} like it" if others else ""
        text = UNREAD_MODULES.format(place=f"{path}:{line}", others=more)
        return {"path": path, "line": line, "others": others, "text": text}

    def origin_line(self) -> list[str]:
        """`unread_modules` as the text prints it, right under the verdict."""
        origin = self.unread_modules() if self.show_origin else None
        return [origin["text"]] if origin is not None else []

    def ledger_problems(self) -> list[Problem]:
        equality = self.summary.equality
        out = self.moved_problems(self.moved_findings())
        if equality is not None and not equality.equal:
            out.extend(self.header_problems())
            out.extend(self.stale_problems(self.summary.stale_findings()))
            out.extend(self.lost_level_problems())
            out.extend(self.new_level_problems())
        out.extend(self.growth_problems())
        return out

    def moved_problems(self, moved: list[FindingRecord]) -> list[Problem]:
        if not moved:
            return []
        ledger = self.policy.ledger
        return [
            Problem(
                "ledger-moved",
                f"{plural(len(moved), 'finding')} moved, and {ledger} records the old place.",
                rows=tuple(f"moved  {render_key(finding.key)}" for finding in moved),
                items=tuple(key_json(finding.key) for finding in moved),
                why="a ledger line names the place of a finding. A move to a new place adds no debt.",
                ways=(("safe", WRITE_MOVES.format(ledger=ledger, program=self.program)),),
            )
        ]

    def header_problems(self) -> list[Problem]:
        equality = self.summary.equality
        if equality is None:
            return []
        if equality.conflicted:
            ledger = self.policy.ledger
            return [
                Problem(
                    "ledger-conflict",
                    f"{ledger} holds git conflict markers.",
                    why="the ledger is generated, so a conflict in it is resolved by writing it again, not by hand.",
                    ways=(("safe", CONFLICT_WAY.format(ledger=ledger, program=self.program)),),
                )
            ]
        return [
            Problem(
                "ledger-header", f"{self.policy.ledger}: {header}.", ways=(("person", "stop and tell the person."),)
            )
            for header in equality.header
        ]

    def stale_problems(self, findings: list[LineDiff]) -> list[Problem]:
        """The ledger's lines of findings that the code no longer has, as one problem."""
        if not findings:
            return []
        ledger = self.policy.ledger
        return [
            Problem(
                "ledger-stale",
                f"{ledger} records {plural(len(findings), 'finding')} that the code no longer has.",
                rows=tuple(f"stale  {render_key(d.key)}  {d.recorded} -> {d.scanned}" for d in findings),
                items=tuple(diff_json(d) for d in findings),
                why="the ledger must equal the scan, so a fixed finding leaves the ledger.",
                ways=(("safe", SHRINK.format(ledger=ledger, program=self.program)),),
            )
        ]

    def lost_levels(self) -> list[LineDiff]:
        equality = self.summary.equality
        return [d for d in equality.stale if is_level_line(d.key)] if equality is not None else []

    def lost_level_problems(self) -> list[Problem]:
        lost = self.lost_levels()
        if not lost:
            return []
        ledger = self.policy.ledger
        verb = "passes" if len(lost) == 1 else "pass"
        return [
            Problem(
                "level-lost",
                f"{ledger} records {plural(len(lost), 'group')} that no longer {verb} a level.",
                rows=tuple(f"stale  {render_key(d.key)}  {d.recorded} -> {d.scanned}" for d in lost),
                items=tuple(diff_json(d) for d in lost),
                why=(
                    "a level line records a group that passes a level. "
                    "The code no longer passes it, so the group loses the level."
                ),
                ways=(("person", LOSE_LEVEL.format(ledger=ledger, program=self.program)),),
            )
        ]

    def new_level_problems(self) -> list[Problem]:
        equality = self.summary.equality
        levels = [d for d in equality.new if is_level_line(d.key)] if equality is not None else []
        if not levels:
            return []
        ledger = self.policy.ledger
        fix = (
            f"run `{self.program} check --write-ledger`, then stage {ledger}. "
            "A level line records a group that passes a level, and it is no debt."
        )
        return [
            Problem(
                "level-new",
                f"{ledger} does not record {plural(len(levels), 'group')} that now pass a level.",
                rows=tuple(f"new  {render_key(d.key)}".replace("\t", " ") for d in levels),
                items=tuple(diff_json(d) for d in levels),
                ways=(("safe", fix),),
                shown=None,
            )
        ]

    def growth_problems(self) -> list[Problem]:
        if not self.grown:
            return []
        fix = "new debt needs a person. Remove the lines and fix the findings, or stop and tell the person."
        return [
            Problem(
                "ledger-growth",
                f"This change adds {plural(len(self.grown), 'line')} to {self.policy.ledger}, with no policy change.",
                rows=tuple(change_row(change) for change in self.grown),
                items=tuple({**key_json(key), "before": before, "after": after} for key, before, after in self.grown),
                ways=(("person", fix),),
            )
        ]

    def exception_problems(self) -> list[Problem]:
        exceptions = self.policy.exceptions
        summary = self.summary
        out = [
            Problem(
                "exception-stale",
                f"{exceptions}: {label} matches no finding.",
                items=({"exception": label},),
                ways=(("safe", "remove the exception. The finding that it allowed is gone."),),
            )
            for label in summary.exceptions.stale
        ]
        person = "a person writes and reviews exceptions. Do not write or complete one to make this check pass."
        out.extend(
            Problem("exception-invalid", f"{problem}.", ways=(("person", person),))
            for problem in summary.exceptions.problems
        )
        return out

    def claim_ways(self, name: str, where: str) -> tuple[tuple[str, str], ...]:
        """Dropping the claim needs a person: it takes the product out of isolation, which its owners
        decide. A claim that narrows an input list a person keeps can also watch the file a reason
        names; a claim read from a key has no list, since hoglint derives the watched files."""
        rows = f"`{self.rerun} --rule <rule>` lists the rows of a rule."
        if name not in self.policy.claims_in_lists:
            return (
                ("care", f"Fix each reason in the code. {rows}"),
                (
                    "person",
                    f"To remove the claim in {where}, stop and tell the person. The group then claims no level, "
                    "its full test suite runs on every change, and the product is no longer isolated.",
                ),
            )
        return (
            (
                "safe",
                f"If a reason names a file that is not watched, add the file to the watched inputs in {where}. "
                "This can only run more tests, never fewer.",
            ),
            ("care", f"Fix each other reason in the code. {rows}"),
            (
                "person",
                f"To drop the narrowing in {where}, stop and tell the person. The group then claims no level, "
                "its full test suite runs on every change, and the product is no longer isolated.",
            ),
        )

    def claim_problems(self, detailed: bool | None = None) -> list[Problem]:
        """With `detailed` (the full view's default), one problem per failed claim with each
        reason; else one problem for all of them, a row per group with its reasons counted by
        rule."""
        failed = self.summary.failed_claims()
        out = []
        if detailed is None:
            detailed = self.show_all
        if detailed:
            for name, group, where, reasons in failed:
                out.append(
                    Problem(
                        "claim-failed",
                        f"{group} claims the level {name} in {where}, and fails it ({plural(len(reasons), 'reason')}).",
                        rows=tuple(reasons),
                        items=({"level": name, "group": group, "file": where},),
                        ways=self.claim_ways(name, where),
                        notes=(CLAIM_NOTE,),
                        shown=None,
                    )
                )
        elif failed:
            rows = []
            for name, group, where, reasons in failed:
                counts = Counter(reason.split(":", 1)[0] for reason in reasons)
                by_rule = ", ".join(f"{count} x {rule}" for rule, count in counts.most_common())
                rows.append(f"{group} claims {name} in {where}: {by_rule}")
            verb = "claims a level and fails it" if len(failed) == 1 else "claim a level and fail it"
            where = failed[0][2] if len(failed) == 1 else "the file that the row of the group names"
            out.append(
                Problem(
                    "claim-failed",
                    f"{plural(len(failed), 'group')} {verb}.",
                    rows=tuple(rows),
                    ways=self.claim_ways(failed[0][0], where),
                    notes=(CLAIM_NOTE,),
                    shown=GROUPS_SHOWN,
                )
            )
        for name, error in sorted(self.summary.claim_errors.items()):
            out.append(
                Problem(
                    "claim-unreadable",
                    f"hoglint cannot read the claims of the level {name}: {error}.",
                    items=({"level": name},),
                    ways=(("person", "stop and tell the person."),),
                )
            )
        return out

    def removal_problems(self) -> list[Problem]:
        """One problem per kind of removal hit, a row per hit, and one for the removal records the
        ledger must keep."""
        if self.removals is None:
            return []
        return [*self.hit_problems(self.removals.hits), *self.missing_record_problems()]

    def hit_problems(self, hits: list[RemovalHit]) -> list[Problem]:
        out = []
        for kind, title in HIT_TITLES.items():
            kept = [hit for hit in hits if hit.kind == kind]
            if kept:
                out.append(
                    Problem(
                        f"removal-{kind}",
                        f"{title}:",
                        rows=tuple(hit.why for hit in kept),
                        items=tuple(hit.to_json() for hit in kept),
                        ways=(HIT_WAYS[kind],),
                    )
                )
        return out

    def missing_record_problems(self) -> list[Problem]:
        if self.removals is None or not self.removals.missing_records:
            return []
        missing = self.removals.missing_records
        return [
            Problem(
                "removal-records-missing",
                f"{MISSING_TITLE}:",
                rows=tuple(f"{rule} {package} {origin}" for rule, package, origin in missing),
                items=tuple({"rule": rule, "package": package, "origin": origin} for rule, package, origin in missing),
                ways=(("safe", RECORD_REMOVALS.format(ledger=self.policy.ledger, program=self.program)),),
            )
        ]

    def problems(self, detailed: bool | None = None) -> list[Problem]:
        """Every problem, in the order the text prints them; `detailed` as `claim_problems` takes it."""
        return [
            *self.unknown_problems(),
            *self.removal_problems(),
            *self.ledger_problems(),
            *self.exception_problems(),
            *self.claim_problems(detailed),
        ]

    def expired(self) -> list[tuple[str, str, str]]:
        """(note, exception, review date) of each exception past its review date."""
        exceptions = self.policy.exceptions
        return [
            (
                f"note: {exceptions}: {label} is past its review date {review_by}. A person reviews it; this does not block.",
                label,
                review_by,
            )
            for review_by, label in self.summary.exceptions.expired(self.today)
        ]

    def notes(self) -> list[str]:
        """What a reader should know and what blocks nothing: exceptions past their review date."""
        return self.cut([note for note, _, _ in self.expired()], NOTES_SHOWN)

    # ── views ──

    def advisory_count(self) -> int:
        return len(self.advisory())

    def new_count(self) -> int:
        return len(self.violations())

    def counts(self) -> tuple[int, int, int]:
        """(advisory rows, old unknowns, old findings in the ledger)."""
        old_unknowns = len(self.summary.incomplete) - len(self.blocking_unknowns())
        return self.advisory_count(), old_unknowns, self.summary.findings.count(FindingStatus.ACCEPTED)

    def advisory_unknowns_count(self) -> str:
        """The count of advisory rules' unknowns for the summary lines, when there are any."""
        count = len(self.summary.advisory_incomplete)
        return f"{plural(count, 'advisory unknown')}, " if count else ""

    def verdict(self, violations: list[FindingRecord], problems: list[Problem]) -> str:
        parts = [plural(len(violations), "new finding")] if violations else []
        parts += [problem_count(len(problems), bool(violations))] if problems else []
        return f"hoglint: this commit is blocked: {', '.join(parts)}."

    def headline_line(self) -> str:
        """The verdict the full view and the JSON lead with."""
        violations, problems = self.violations(), self.problems(detailed=True)
        return self.verdict(violations, problems) if violations or problems else NO_NEW_PROBLEMS

    def tally(self) -> dict[str, int]:
        """The unknowns per attribution label, each label every baseline can give also at zero."""
        counts = Counter(self.causes())
        return {
            label.value: counts[label.value] for label in Attribution if counts[label.value] or label in TALLIED_AT_ZERO
        }

    def by_rule(self, violations: list[FindingRecord]) -> list[str]:
        out = ["New findings by rule:"]
        out.extend(f"  {count:4d}  {rule}" for rule, count in Counter(f.rule for f in violations).most_common())
        return out

    def render(self) -> str:
        if self.show_all:
            return self.render_all()
        violations = self.violations()
        problems = self.problems()
        advisory, old_unknowns, accepted = self.counts()
        notes = self.notes()
        if not violations and not problems:
            line = f"hoglint: no new problems ({advisory} advisory rows, {self.advisory_unknowns_count()}{old_unknowns} old unknowns, {accepted} old findings in the ledger)."
            return "\n".join([line, *notes]) + "\n"
        out = [self.verdict(violations, problems), *self.origin_line()]
        if violations:
            out.extend(self.by_rule(violations))
        out.extend([self.guard(violations), ""])
        self.first_problems(problems, out)
        shown = self.first_findings(violations, out)
        rest = len(violations) - shown
        hidden = f"{rest} more findings, " if rest else ""
        out.append(
            f"Not shown: {hidden}{advisory} advisory rows, {self.advisory_unknowns_count()}{old_unknowns} old unknowns, "
            f"{accepted} old findings in the ledger. "
            f"Show every row: {self.rerun} --all. Show one rule: {self.rerun} --rule <rule>."
        )
        out.extend(notes)
        out.append(PAGE)
        return "\n".join(out) + "\n"

    def first_problems(self, problems: list[Problem], out: list[str]) -> None:
        """Appends the problems in full within their budget, at least one, then the titles of a few
        more, and a line that counts the rest."""
        size = len("\n".join(out))
        printed = 0
        for problem in problems:
            block = self.problem_lines(problem)
            if printed and size + len("\n".join(block)) > PROBLEMS_BUDGET:
                break
            out.extend([*block, ""])
            size += len("\n".join(block)) + 2
            printed += 1
        titles = [problem.title for problem in problems[printed:]]
        if not titles:
            return
        out.extend(["More problems:", *self.cut(titles, MORE_HEADLINES), ""])

    def first_findings(self, violations: list[FindingRecord], out: list[str]) -> int:
        """Appends the first finding of each rule in full, then a few more headlines, within the
        budget; returns how many findings it printed."""
        firsts: dict[str, FindingRecord] = {}
        for finding in violations:
            firsts.setdefault(finding.rule, finding)
        printed: list[FindingRecord] = []
        size = len("\n".join(out))
        if firsts:
            out.append(
                f"The first finding of each rule ({min(len(firsts), FIRST_RULES)} of {len(violations)} findings):"
            )
        for finding in list(firsts.values())[:FIRST_RULES]:
            block = self.finding_block(finding, full=True)
            if printed and size + len("\n".join(block)) > FINDINGS_BUDGET:
                break
            out.extend([*block, ""])
            size += len("\n".join(block)) + 2
            printed.append(finding)
        more: list[str] = []
        added = 0
        for finding in [f for f in violations if not any(f is p for p in printed)][:MORE_HEADLINES]:
            block = self.finding_block(finding, full=False)
            size += len("\n".join(block)) + 1
            if size > FINDINGS_BUDGET:
                break
            more.extend(block)
            added += 1
        if more:
            out.extend(["More findings:", *more, ""])
        return len(printed) + added

    def render_all(self) -> str:
        """Every row, or the rows of `rule`: the findings with their rule's words once, the
        advisory rows, the unknowns, the problems and the counts."""
        violations = [f for f in self.violations() if not self.rule or f.rule == self.rule]
        problems = self.problems()
        out = [self.verdict(violations, problems) if violations or problems else NO_NEW_PROBLEMS]
        out.extend(self.origin_line())
        if violations:
            out.extend(self.by_rule(violations))
            out.append(self.guard(violations))
        for problem in problems:
            out.extend(self.problem_lines(problem))
        out.append(f"new findings ({len(violations)})")
        seen: set[str] = set()
        for finding in violations:
            full = finding.rule not in seen
            seen.add(finding.rule)
            out.extend(f"  {line}" for line in self.finding_block(finding, full=full))
        advisory = [f for f in self.advisory() if not self.rule or f.rule == self.rule]
        out.append(f"advisory rows ({len(advisory)})")
        for finding in advisory:
            out.extend(f"  {line}" for line in self.finding_block(finding, full=False))
        if self.touched is not None:
            accepted = [f for f in self.summary.findings.with_status(FindingStatus.ACCEPTED) if self.keep(f)]
            out.append(f"existing debt in touched files (advisory) ({len(accepted)})")
            for finding in accepted:
                out.extend(f"  {line}" for line in self.finding_block(finding, full=False))
        unknowns = [(item, cause) for item, cause in self.unknowns() if not self.rule or item.rule == self.rule]
        out.append(f"unknowns ({len(unknowns)})")
        out.extend(self.unknown_line(item, cause) for item, cause in unknowns)
        advisory_unknowns = [
            item for item in self.summary.advisory_incomplete if not self.rule or item.rule == self.rule
        ]
        if advisory_unknowns:
            out.append(f"advisory unknowns ({len(advisory_unknowns)})")
            out.extend(self.unknown_line(item, "advisory") for item in advisory_unknowns)
        if self.attributed is not None:
            tally = ", ".join(f"{count} {label}" for label, count in self.tally().items())
            out.append(f"unknowns attributed against {self.attributed.against}: {tally}")
        summary = self.summary
        for name, passing in summary.levels.items():
            out.append(f"level {name}: {len(passing)} pass, {len(summary.level_failures.get(name, {}))} fail")
        out.append(f"{summary.findings.count(FindingStatus.ACCEPTED)} findings accepted by the ledger")
        out.extend(self.notes())
        if violations or problems:
            out.append(PAGE)
        return "\n".join(out) + "\n"

    # ── JSON ──

    def blocks(self, finding: FindingRecord) -> bool:
        """Whether a new finding blocks; every one does outside the line scope."""
        return True

    def staged_of(self, finding: FindingRecord) -> bool | None:
        """Whether a row sits on a staged line; None outside the line scope."""
        return None

    def unknown_blocks(self, item: IncompleteRecord, cause: str) -> bool:
        return cause in self.blocking_causes()

    def unknown_staged(self, item: IncompleteRecord) -> bool | None:
        return None

    def finding_json(self, finding: FindingRecord, status: str, blocking: bool) -> dict[str, Any]:
        """A finding row: the words `hoglint query --json` uses for its status, where it is
        shown and every witness. Its rule's why, ways and hint are under `rules`."""
        shown = finding.shown
        path = shown.path if shown is not None and shown.path else None
        return {
            "rule": finding.rule,
            "status": status,
            "blocking": blocking,
            "staged": self.staged_of(finding),
            "identity": list(finding.identity),
            "message": shown.message if shown is not None else None,
            "path": path,
            "line": shown.line if shown is not None and path else None,
            "module": finding.owner or None,
            "owners": list(self.display_owners.of_module(finding.owner)),
            "subjects": list(finding.subjects),
            "unknown": finding.unknown,
            "witnesses": [
                {
                    "kind": witness.kind,
                    "path": witness.path,
                    "line": witness.line,
                    "column": witness.column,
                    "surface": witness.surface,
                    "targets": list(witness.targets),
                }
                for witness in finding.witnesses
            ],
        }

    def unknown_json(self, item: IncompleteRecord, cause: str, blocking: bool | None = None) -> dict[str, Any]:
        return {
            **unknown_data(item, cause),
            "blocking": self.unknown_blocks(item, cause) if blocking is None else blocking,
            "staged": self.unknown_staged(item),
        }

    def problem_json(self, problem: Problem, blocking: bool) -> dict[str, Any]:
        return {
            "kind": problem.kind,
            "title": problem.title,
            "blocking": blocking,
            "rows": [row.replace("\t", " ") for row in problem.rows],
            "items": list(problem.items),
            "why": problem.why,
            "ways": ways_json(problem.ways),
            "explain": f"{self.program} explain {problem.see}" if problem.see else None,
            "notes": list(problem.notes),
        }

    def finding_rows(self) -> list[dict[str, Any]]:
        """Every new finding, moved finding and advisory row."""
        rows = [self.finding_json(f, "new", self.blocks(f)) for f in self.violations()]
        rows += [self.finding_json(f, "moved", False) for f in self.moved_findings()]
        rows += [self.finding_json(f, "advisory", False) for f in self.advisory()]
        return rows

    def json_problems(self) -> list[tuple[Problem, bool]]:
        """Every problem, each with whether it blocks."""
        return [(problem, True) for problem in self.problems(detailed=True)]

    def lines_json(self) -> dict[str, Any] | None:
        """The line scope's own part; None outside it."""
        return None

    def rule_json(self, name: str) -> dict[str, Any]:
        spec = self.policy.rules.get(name)
        return {
            "advisory": name in self.summary.advisory,
            "why": spec.why if spec is not None else "",
            "ways": ways_json([(way.safety, way.text) for way in spec.ways]) if spec is not None else [],
            "explain": f"{self.program} explain {name}" if spec is not None else None,
        }

    def verdict_json(self) -> dict[str, Any]:
        summary = self.summary
        code = self.exit_code()
        advisory, old_unknowns, accepted = self.counts()
        return {
            "command": "check",
            "exit_code": code,
            "verdict": VERDICTS[code],
            "attribution": (
                {"against": self.attributed.ref or self.attributed.against, "counts": self.tally()}
                if self.attributed is not None
                else None
            ),
            "counts": {
                "new": self.new_count(),
                "advisory": advisory,
                "moved": len(self.moved_findings()),
                "accepted": accepted,
                "old_unknowns": old_unknowns,
                "advisory_unknowns": len(summary.advisory_incomplete),
            },
        }

    def to_json(self) -> dict[str, Any]:
        """The report in the JSON contract: every row, sorted, none cut."""
        findings = sorted(self.finding_rows(), key=row_order)
        unknowns = sorted((self.unknown_json(item, cause) for item, cause in self.unknowns()), key=row_order)
        advisory_unknowns = sorted(
            (self.unknown_json(item, "advisory", False) for item in self.summary.advisory_incomplete), key=row_order
        )
        problems = self.json_problems()
        lines = self.lines_json()
        rows = [*findings, *unknowns, *advisory_unknowns, *(lines or {}).get("debt", [])]
        used = {row["rule"] for row in rows} | {problem.see for problem, _ in problems if problem.see}
        used |= {item["rule"] for problem, _ in problems for item in problem.items if "rule" in item}
        summary = self.summary
        origin = self.unread_modules()
        return {
            "format": FORMAT,
            **self.verdict_json(),
            **({"unread_modules": origin} if origin is not None else {}),
            "headline": self.headline_line(),
            "findings": findings,
            "unknowns": unknowns,
            "advisory_unknowns": advisory_unknowns,
            "problems": [self.problem_json(problem, blocking) for problem, blocking in problems],
            "rules": {name: self.rule_json(name) for name in sorted(used)},
            "levels": {
                name: {"pass": len(passing), "fail": len(summary.level_failures.get(name, {}))}
                for name, passing in summary.levels.items()
            },
            "notes": [
                {"text": note, "exception": label, "review_by": review_by} for note, label, review_by in self.expired()
            ],
            "lines": lines,
        }


def row_order(row: dict[str, Any]) -> tuple[Any, ...]:
    """The order of finding and unknown rows in the JSON: by rule and place, then by the whole row."""
    return row["rule"], row["path"] or "", row["line"] or 0, json.dumps(row, sort_keys=True)
