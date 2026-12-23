"""`hoglint compare --base <ref>`: what a change does to findings, debt and policy.

It lists apart:
- findings resolved and findings new,
- ledger lines added and removed; an added and a removed line on one growth key with the same
  count is a zero-net swap and shows as one,
- existing debt in the modules the change touches (advisory),
- policy entries changed, each labelled tighten or relax by running both policies on both
  snapshots (anything hoglint cannot classify counts as relax),
- new (package pair, edge kind, context) triples,
- growth by attribution, debt the new engine, policy or environment no longer sees, and
  incomplete results split into introduced, ambiguous, exposed and inherited.

A base that has hoglint but whose engine cannot run, cannot be found or is pinned nowhere, or
that fails a producer that the head runs, is incomplete (exit 2), never a skip. Only a base with
no config predates hoglint and skips the growth check.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from hoglint.config.schema import canonical
from hoglint.ledger.errors import EngineError
from hoglint.ledger.file import LedgerFile, LineKey, render_key
from hoglint.ledger.growth import AttributionCheck, GrowthItem, GrowthKey, GrowthResult, Renames, Retargets, growth_key
from hoglint.ledger.obligations import BLOCKING, Attribution, Labels, attribute, expose, rows
from hoglint.ledger.removals import NEW_ROWS_TITLE, RemovalResult, removal_sections
from hoglint.ledger.scan import Obligation, ScanSummary, Triple
from hoglint.model import IncompleteCause, IncompleteKind, LimitSite
from hoglint.output import FORMAT, VERDICTS, Section
from hoglint.report import key_json

EXCEPTION_ENTRY = "exception"
FILE_ENTRY = "file"
RULE_SECTION = "rules."
# The rows each section of compare's short view shows.
SHOWN_ROWS = 10
LEVEL_SECTION = "levels."


@dataclass(frozen=True, slots=True)
class PolicyChange:
    entry: str
    change: str  # added | removed | changed
    label: str  # tighten | relax | neutral
    why: str


@dataclass(frozen=True, slots=True)
class Swap:
    key: GrowthKey
    removed: LineKey
    added: LineKey
    count: int


@dataclass(frozen=True, slots=True)
class RawPolicy:
    """One side's policy as written: the expanded config, the exception entries, and the content
    digest of each policy data file."""

    config: dict[str, Any] = field(default_factory=dict)
    exceptions: list[dict[str, Any]] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)


def producer_failures(summary: ScanSummary) -> list[str]:
    """Why each producer of the scan failed, in the scan's order."""
    return [
        item.reason
        for item in summary.incomplete
        if item.kind is IncompleteKind.PRODUCER_FAILED and item.cause is IncompleteCause.EXTRACTOR
    ]


@dataclass(frozen=False, slots=True)
class Scans:
    """head: head code, head policy. base_head: base code, head policy (same engine as head).
    base and head_base use the base engine and base policy; None when the base has no hoglint or
    its engine could not run fully (`base_failure` says which; a base that pins an engine this run
    cannot find, or pins none, is a failure too; a base with no config predates hoglint).
    `base_not_judged`: the failure is the base engine's, which could not install, start or answer
    (exit 3); else the base pins no engine and compare cannot decide (exit 2).
    `base_from_store`: a stored summary stood in for the base scan; None when there is none."""

    head: ScanSummary
    base_head: ScanSummary | None = None
    base: ScanSummary | None = None
    head_base: ScanSummary | None = None
    base_failure: str = ""
    base_not_judged: bool = False
    base_source: str = ""
    base_from_store: bool | None = None

    def fail_base_engine(self, reason: str) -> None:
        """The base engine could not run: compare did not judge the change (exit 3)."""
        self.base_failure = reason
        self.base_not_judged = True
        self.base_from_store = None

    def drop_incomplete_base(self) -> None:
        """A scan of the base engine with a producer failure that the head scan does not have is
        no reference: the base engine missed something of this environment, so the head's
        unknowns would look introduced. Compare then did not judge the change (exit 3), and the
        head's unknowns are judged against base code under the head engine."""
        known = set(producer_failures(self.head))
        for scan in (self.base, self.head_base):
            if scan is None:
                continue
            failures = [reason for reason in producer_failures(scan) if reason not in known]
            if failures:
                self.fail_base_engine(f"the base engine could not run fully in this environment: {failures[0]}")
                self.base = None
                self.head_base = None
                return


def growth_row(item: GrowthItem) -> str:
    return f"{item.rule} {' '.join(item.key)}: {item.before} -> {item.after}"


def growth_json(item: GrowthItem) -> dict[str, Any]:
    return {"rule": item.rule, "key": list(item.key), "before": item.before, "after": item.after}


def grown(key: str, title: str, items: list[GrowthItem], fails: bool = False, review: bool = False) -> Section:
    return Section(key, title, [growth_row(g) for g in items], partial(growths_json, items), fails, review)


def counted(key: str, title: str, lines: list[tuple[LineKey, int]]) -> Section:
    """A section of ledger lines, each with its count."""
    return Section(
        key,
        title,
        [f"{render_key(line)}  {count}" for line, count in lines],
        lambda: [{**key_json(line), "count": count} for line, count in lines],
    )


def growths_json(items: list[GrowthItem]) -> list[dict[str, Any]]:
    return [growth_json(g) for g in items]


def obligations_json(obligations: list[Obligation]) -> list[dict[str, Any]]:
    return [{"rule": rule, "key": key, "reason": reason} for rule, key, reason in obligations]


EXPORTS_TITLE = "old couplings an export this change adds makes findings, in files it does not touch (review)"
POLICY_ALLOWED_TITLE = "code growth the change's own policy change allows (needs a person's review)"
LIMITS_TITLE = "new or changed limit sites: the reading does not follow them (a person's review; never blocks)"
UNWATCHED_TITLE = "files that stop being watched (advisory: a change to one no longer runs the full suite)"
RETARGETS_TITLE = "admitted retargets: a target renamed or split, its importers follow it (review)"
EXCEPTED_TITLE = "code growth a new exception allows (needs a person's review)"
SHRINK_TITLE = "debt the new scanner, policy or environment no longer sees (review)"
# The sections compare's short view prints when they have rows, in order; the review sections
# print under one heading.
SHORT_FAILING = (
    "code_growth",
    "removal_comebacks",
    "removal_records_in_use",
    "clean_package_hits",
    "missing_removal_records",
    "incomplete_introduced",
    "incomplete_ambiguous",
    "incomplete_exposed",
)
SHORT_REVIEW = (
    "admitted_moves",
    "admitted_retargets",
    "admitted_exports",
    "excepted_growth",
    "policy_allowed_growth",
    "policy_changes",
    "shrink",
    "new_limit_sites",
)
# The sections of the full view, in order: those before the growth check's note, then those after.
ALL_BEFORE_GROWTH = (
    "findings_resolved",
    "findings_new",
    "ledger_lines_added",
    "ledger_lines_removed",
    "zero_net_swaps",
    "touched_debt",
    "policy_changes",
    "new_group_edges",
    "new_limit_sites",
    "unwatched_files",
)
ALL_AFTER_GROWTH = (
    "code_growth",
    "removal_comebacks",
    "removal_records_in_use",
    "clean_package_hits",
    "missing_removal_records",
    "new_crossings",
    "admitted_moves",
    "admitted_retargets",
    "admitted_exports",
    "excepted_growth",
    "policy_allowed_growth",
    "rule_growth",
    "shrink",
    "incomplete_introduced",
    "incomplete_ambiguous",
    "incomplete_exposed",
    "incomplete_inherited",
)
# What compare says on top of its output and on stderr when the base has no hoglint and no base
# failure blocks. Without a base scan the growth check is skipped.
BASE_PREDATES = "note: the base commit predates hoglint, so it was not scanned."
# The exit code of a comparison whose base engine could not run: the change was not judged, as
# when hoglint could not run at all, so a hook that continues on exit 3 continues.
NOT_JUDGED = 3


@dataclass(frozen=False, slots=True)
class CompareReport:
    reference: str = ""
    base_failure: str = ""
    # The base failure is the base engine's: compare did not judge the change (exit 3).
    base_not_judged: bool = False
    base_source: str = ""
    # Whether a stored summary stood in for the base scan; None when there is no base scan.
    base_from_store: bool | None = None
    # Where the head's summary came from when a stored one stood in for the run; empty for a run.
    head_source: str = ""
    head_from_store: bool | None = None
    # BASE_PREDATES when the base has no hoglint; else empty.
    base_note: str = ""
    resolved: list[LineKey] = field(default_factory=list)
    new: list[LineKey] = field(default_factory=list)
    ledger_added: list[tuple[LineKey, int]] = field(default_factory=list)
    ledger_removed: list[tuple[LineKey, int]] = field(default_factory=list)
    swaps: list[Swap] = field(default_factory=list)
    touched_debt: list[tuple[LineKey, int]] = field(default_factory=list)
    policy: list[PolicyChange] = field(default_factory=list)
    new_triples: list[Triple] = field(default_factory=list)
    growth: GrowthResult = field(default_factory=GrowthResult)
    # The head lines above the base that growth admits: the head check asks the ledger to record
    # them (`ledger-moved`), as `check` does, never to fix them.
    moved: frozenset[LineKey] = frozenset()
    labels: Labels = field(default_factory=dict)
    # What differs between the base scan and base code under the head's engine and policy, in the
    # words of `Envelope.causes`: the change that exposes old unknowns.
    exposed_causes: list[str] = field(default_factory=list)
    # Files a group watches at the base and no longer at the head, under the head's policy, as
    # (group, path, why it was watched): the test selection then skips more for them. Advisory
    # (hoglint/watched.py `stopped_watching`).
    unwatched: list[tuple[str, str, str]] = field(default_factory=list)
    # Sites where a written limit of the watched reading applies at the head and not at the base
    # (`new_limit_sites`): a person's review, never a failure.
    new_limits: list[LimitSite] = field(default_factory=list)
    # The head's line that leaves every module unread, as the head check words it
    # (`CheckReport.unread_modules`); empty for none.
    origin: str = ""
    # What the removal records and clean packages say of the change (hoglint/ledger/removals.py),
    # and the command that writes the records it owes.
    removals: RemovalResult = field(default_factory=RemovalResult)
    removals_rerun: str = "hoglint check --write-ledger"
    # The new rows of a rule with removal records that nothing blocks, by target, with the
    # target's owners (`rows_by_target`): each as its row and its data.
    new_crossings: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def incomplete(self, label: Attribution) -> list[Obligation]:
        return [obligation for attribution, obligation in rows(self.labels) if attribution is label]

    def exposing_change(self) -> str:
        return " and ".join(self.exposed_causes) or "scanner or policy"

    def unknown_sections(self) -> list[tuple[Attribution, str]]:
        """Each label of the unknowns, with its section title: the blocking ones, then the old ones."""
        return [
            (Attribution.INTRODUCED, "incomplete, introduced (blocks)"),
            (Attribution.AMBIGUOUS, "incomplete, ambiguous replacement (blocks)"),
            (
                Attribution.EXPOSED,
                f"incomplete, exposed by the {self.exposing_change()} change in code the base already had (blocks)",
            ),
            (Attribution.INHERITED, "incomplete, inherited (reported)"),
        ]

    def sections(self) -> dict[str, Section]:
        """Every section of the report, by key. The full view, the short view and the JSON all
        read them from here."""
        growth = self.growth
        swaps = [
            f"{s.key[0]} {' '.join(s.key[1])}: {render_key(s.removed)} -> {render_key(s.added)} ({s.count})"
            for s in self.swaps
        ]
        policy = [f"{c.label:8} {c.change:8} {c.entry}  ({c.why})" for c in self.policy]
        causes = "+".join(growth.shrink_causes)
        sections = [
            Section(
                "findings_resolved",
                "findings resolved",
                [render_key(key) for key in self.resolved],
                lambda: [key_json(key) for key in self.resolved],
            ),
            Section(
                "findings_new",
                "findings new",
                [render_key(key) for key in self.new],
                lambda: [key_json(k) for k in self.new],
            ),
            counted("ledger_lines_added", "ledger lines added", self.ledger_added),
            counted("ledger_lines_removed", "ledger lines removed", self.ledger_removed),
            Section(
                "zero_net_swaps",
                "zero-net swaps",
                swaps,
                lambda: [
                    {
                        "rule": s.key[0],
                        "key": list(s.key[1]),
                        "removed": key_json(s.removed),
                        "added": key_json(s.added),
                        "count": s.count,
                    }
                    for s in self.swaps
                ],
            ),
            counted("touched_debt", "existing debt in touched modules (advisory)", self.touched_debt),
            Section(
                "policy_changes",
                "policy entries changed",
                policy,
                lambda: [{"entry": c.entry, "change": c.change, "label": c.label, "why": c.why} for c in self.policy],
                review=True,
            ),
            Section(
                "new_group_edges",
                "new group edges (pair, kind, context)",
                [" ".join(t) for t in self.new_triples],
                lambda: [{"source": t[0], "target": t[1], "kind": t[2], "context": t[3]} for t in self.new_triples],
            ),
            Section(
                "new_limit_sites",
                LIMITS_TITLE,
                [site.row() for site in self.new_limits],
                lambda: [site.to_json() for site in self.new_limits],
                review=True,
            ),
            Section(
                "unwatched_files",
                UNWATCHED_TITLE,
                [f"{group}: {path} (was: {why})" for group, path, why in self.unwatched],
                lambda: [{"group": group, "path": path, "was": why} for group, path, why in self.unwatched],
            ),
            grown("code_growth", "code growth (fails)", growth.code_growth, fails=True),
            *removal_sections(self.removals, self.removals_rerun),
            Section(
                "new_crossings",
                NEW_ROWS_TITLE,
                [row for row, _ in self.new_crossings],
                lambda: [d for _, d in self.new_crossings],
            ),
            grown("admitted_moves", "admitted moves (review)", growth.admitted_moves, review=True),
            grown("admitted_retargets", RETARGETS_TITLE, growth.retargets, review=True),
            grown("admitted_exports", EXPORTS_TITLE, growth.admitted_exports, review=True),
            grown("excepted_growth", EXCEPTED_TITLE, growth.excepted, review=True),
            grown("policy_allowed_growth", POLICY_ALLOWED_TITLE, growth.policy_allowed, review=True),
            grown("rule_growth", "rule growth (passes)", growth.rule_growth),
            Section(
                "shrink",
                SHRINK_TITLE,
                [f"{growth_row(g)}  [{causes}]" for g in growth.shrink],
                lambda: [{**growth_json(g), "causes": list(growth.shrink_causes)} for g in growth.shrink],
                review=True,
            ),
        ]
        for label, title in self.unknown_sections():
            obligations = self.incomplete(label)
            sections.append(
                Section(
                    f"incomplete_{label.value}",
                    title,
                    [f"{rule}: {reason}" for rule, _, reason in obligations],
                    partial(obligations_json, obligations),
                    fails=label in BLOCKING,
                )
            )
        return {section.key: section for section in sections}

    def counts(self) -> dict[str, int]:
        """What the short view's last line counts."""
        return {
            "findings_new": len(self.new),
            "findings_resolved": len(self.resolved),
            "ledger_lines_added": len(self.ledger_added),
            "ledger_lines_removed": len(self.ledger_removed),
            "zero_net_swaps": len(self.swaps),
            "rule_growth": len(self.growth.rule_growth),
            "new_group_edges": len(self.new_triples),
            "old_unknowns": len(self.incomplete(Attribution.INHERITED)),
        }

    @property
    def blocking_unknowns(self) -> bool:
        """An unknown the head has and the reference lacks: introduced, ambiguous or exposed."""
        return any(label in BLOCKING for items in self.labels.values() for label in items)

    @property
    def blocking(self) -> bool:
        return bool(self.base_failure) or self.blocking_unknowns

    def exit_code(self, head_failed: bool, head_blocking: bool = False) -> int:
        """A blocking unknown of the head's own run, or one the head adds to base code under the
        head's engine, is an answer about the code (exit 2), and so is a failing head check (exit
        1); past that, a base engine that could not run leaves the change not judged (exit 3).
        When the base engine failed, the labels come from base code under the head's engine, so a
        base failure never hides what the head alone blocks on."""
        if head_blocking:
            return 2
        if self.base_not_judged:
            if self.blocking_unknowns:
                return 2
            return 1 if head_failed else NOT_JUDGED
        if self.blocking:
            return 2
        return 1 if head_failed or self.growth.failed or self.removals.failed else 0

    def base_failure_line(self) -> str:
        if self.base_not_judged:
            return f"base engine could not run (not judged): {self.base_failure}"
        return f"base scan failed (blocks): {self.base_failure}"

    def verdict(self, code: int) -> str:
        """What the comparison decides, and what fails in it."""
        fails = []
        if self.base_not_judged:
            fails.append("the base engine could not run")
        elif self.base_failure:
            fails.append("the base scan failed")
        if self.growth.code_growth:
            fails.append(f"{len(self.growth.code_growth)} growth keys grew from code")
        if self.removals.hits:
            fails.append(f"{len(self.removals.hits)} removal-record or clean-package hits")
        if self.removals.missing_records:
            fails.append(f"{len(self.removals.missing_records)} removal records missing")
        unknowns = len(self.incomplete(Attribution.INTRODUCED)) + len(self.incomplete(Attribution.AMBIGUOUS))
        if unknowns:
            fails.append(f"{unknowns} new unknowns")
        exposed = len(self.incomplete(Attribution.EXPOSED))
        if exposed:
            fails.append(f"{exposed} old unknowns the {self.exposing_change()} change exposes")
        if code and not fails:
            fails.append("the head check below fails")
        verdict = {0: "passes", 1: "fails", 2: "cannot be decided", NOT_JUDGED: "was not judged"}[code]
        return f"hoglint compare: the change {verdict}" + (f": {'; '.join(fails)}." if fails else ".")

    def render(self, code: int, rerun: str) -> str:
        """The comparison as CI's reader needs it: the verdict, what fails, what a person reviews,
        and one line of counts. Each section shows its first rows; `render_all` shows them all."""
        out: list[str] = [self.verdict(code)]
        if self.origin:
            out.append(self.origin)
        if self.base_note:
            out.append(self.base_note)
        if self.base_failure:
            out.append(self.base_failure_line())
        if self.base_source:
            out.append(f"base summary: {self.base_source}")
        if self.head_source:
            out.append(f"head summary: {self.head_source}")
        if self.growth.skipped:
            out.append(f"growth check skipped: {self.growth.skipped}")

        sections = self.sections()
        more = f"{rerun} --all"

        def section(key: str) -> None:
            if sections[key].rows:
                out.extend(sections[key].lines(SHOWN_ROWS, more))

        for key in SHORT_FAILING:
            section(key)
        if any(sections[key].rows for key in SHORT_REVIEW):
            out.append("Needs a person's review (it passes here; the owners of the files hold the gate):")
            for key in SHORT_REVIEW:
                section(key)
        section("unwatched_files")
        section("new_crossings")
        counts = self.counts()
        out.append(
            f"counts: findings new {counts['findings_new']}, resolved {counts['findings_resolved']}; ledger lines added "
            f"{counts['ledger_lines_added']}, removed {counts['ledger_lines_removed']}; zero-net swaps "
            f"{counts['zero_net_swaps']}; rule growth {counts['rule_growth']}; new group edges "
            f"{counts['new_group_edges']}; old unknowns {counts['old_unknowns']}. Show every section: {rerun} --all."
        )
        return "\n".join(out) + "\n\n"

    def render_all(self) -> str:
        out: list[str] = [line for line in (self.origin, self.base_note) if line]
        sections = self.sections()

        def section(key: str) -> None:
            if sections[key].rows or not sections[key].hide_empty:
                out.extend(sections[key].lines())

        if self.base_failure:
            out.append(self.base_failure_line())
        if self.base_source:
            out.append(f"base summary: {self.base_source}")
        if self.head_source:
            out.append(f"head summary: {self.head_source}")
        if self.reference:
            out.append(f"findings and new pairs are against {self.reference}")
        for key in ALL_BEFORE_GROWTH:
            section(key)
        if self.growth.skipped:
            out.append(f"growth check skipped: {self.growth.skipped}")
        for key in ALL_AFTER_GROWTH:
            section(key)
        return "\n".join(out) + "\n"

    def review_rows(self) -> list[dict[str, Any]]:
        """The growth that passes only because a person reviews it, as one list for CI to surface:
        `rule`, `key`, `from` and `to` (the base scan's debt on the key, base code under the base
        policy, and the head scan's, head code under the head policy) and `why` it passed."""
        growth = self.growth
        reasons = (
            ("move", growth.admitted_moves),
            ("retarget", growth.retargets),
            ("export", growth.admitted_exports),
            ("exception", growth.excepted),
            ("policy", growth.policy_allowed),
        )
        rows = [
            {
                "rule": item.rule,
                "key": list(item.key),
                "from": item.before,
                "to": growth.head_debt.get((item.rule, item.key), 0),
                "why": why,
            }
            for why, items in reasons
            for item in items
        ]
        rows += [
            {
                "rule": item.rule,
                "key": list(item.key),
                "from": growth.base_debt.get((item.rule, item.key), 0),
                "to": item.after,
                "why": "shrink",
            }
            for item in growth.shrink
        ]
        return rows

    def to_json(self, code: int, check: dict[str, Any]) -> dict[str, Any]:
        """The report as format 1 of the JSON contract, every section whole, with the head's
        `check` report. `review_required` says whether any section a person reviews has a row,
        whatever the exit code: a passing change can still need one."""
        sections = self.sections()
        return {
            "format": FORMAT,
            "command": "compare",
            "exit_code": code,
            "verdict": VERDICTS[code],
            "headline": self.verdict(code),
            "base": {
                "reference": self.reference,
                "failure": self.base_failure,
                "source": self.base_source,
                "from_store": self.base_from_store,
                "note": self.base_note,
                "growth_skipped": self.growth.skipped,
            },
            "head": {"source": self.head_source, "from_store": self.head_from_store},
            "sections": {key: section.to_json() for key, section in sections.items()},
            "counts": self.counts(),
            "review_required": any(section.review and section.rows for section in sections.values()),
            "review": self.review_rows(),
            "check": check,
        }


def new_limit_sites(base: list[LimitSite], head: list[LimitSite]) -> list[LimitSite]:
    """The head's limit sites the base does not have: a new site, or one whose operation
    changed. Sites match by limit, file, enclosing def and operation (`LimitSite.key`), counted, so
    a site that only moves to another line stays quiet and a second one of the same kind shows."""
    left = Counter(site.key() for site in base)
    out = []
    for site in head:
        if left[site.key()]:
            left[site.key()] -= 1
            continue
        out.append(site)
    return out


def policy_entries(policy: RawPolicy) -> dict[str, str]:
    """Each reviewable unit of policy: a named entry, a plain setting, an assignment, an exception,
    a data file."""
    out: dict[str, str] = {}
    for section, value in policy.config.items():
        if section == "assign":
            for entry in value:
                text = canonical(entry)
                out[f"assign {text}"] = text
        elif isinstance(value, dict):
            for name, entry in value.items():
                out[f"{section}.{name}"] = canonical(entry)
        else:
            out[section] = canonical(value)
    for entry in policy.exceptions:
        text = canonical(entry)
        out[f"{EXCEPTION_ENTRY} {text}"] = text
    for path, digest in policy.files.items():
        out[f"{FILE_ENTRY} {path}"] = digest
    return out


def blocking(summary: ScanSummary) -> set[LineKey]:
    """The findings that block: those of a rule that is not advisory."""
    return {key for key in summary.finding_keys() if key[0] not in summary.advisory}


@dataclass(frozen=False, slots=True)
class Evidence:
    """What changes when only the policy changes, on base code and on head code. Findings are kept
    as ledger keys, so a finding that changes on both snapshots counts once."""

    lost: set[LineKey] = field(default_factory=set)
    gained: set[LineKey] = field(default_factory=set)
    levels_gained: set[str] = field(default_factory=set)
    levels_lost: set[str] = field(default_factory=set)

    def add(self, old: ScanSummary, new: ScanSummary) -> None:
        old_keys, new_keys = old.finding_keys(), new.finding_keys()
        self.lost |= old_keys - new_keys
        self.gained |= new_keys - old_keys
        # A finding that stays but no longer blocks (a rule's `report`, `ledger` or `replace` made
        # it advisory) is lost all the same; one that starts to block is gained.
        old_blocking, new_blocking = blocking(old), blocking(new)
        self.lost |= old_blocking - new_blocking
        self.gained |= new_blocking - old_blocking
        for name in set(old.levels) | set(new.levels):
            before, after = set(old.levels.get(name, ())), set(new.levels.get(name, ()))
            if after - before:
                self.levels_gained.add(name)
            if before - after:
                self.levels_lost.add(name)


class PolicyClassifier:
    """Labels a changed entry by its effect, judged on both snapshots."""

    def __init__(self, evidence: Evidence | None) -> None:
        self.evidence = evidence

    def label(self, entry: str, change: str) -> tuple[str, str]:
        if entry.startswith(EXCEPTION_ENTRY):
            return (
                ("relax", "an exceptions addition allows a use")
                if change == "added"
                else ("tighten", "exception removed")
            )
        evidence = self.evidence
        if evidence is None:
            return "relax", "base scanner unavailable, so the effect cannot be classified"
        if entry.startswith(RULE_SECTION):
            rule = entry.removeprefix(RULE_SECTION)
            lost = sum(1 for key in evidence.lost if key[0] == rule)
            gained = sum(1 for key in evidence.gained if key[0] == rule)
            return self.judge(lost, gained, set(), set())
        if entry.startswith(LEVEL_SECTION):
            name = entry.removeprefix(LEVEL_SECTION)
            gained = {name} & evidence.levels_gained
            lost = {name} & evidence.levels_lost
            return self.judge(0, 0, gained, lost)
        return self.judge(len(evidence.lost), len(evidence.gained), evidence.levels_gained, evidence.levels_lost)

    @staticmethod
    def judge(lost: int, gained: int, levels_gained: set[str], levels_lost: set[str]) -> tuple[str, str]:
        if lost or levels_gained:
            parts = [f"{lost} findings disappear"] if lost else []
            parts += [f"more groups pass {name}" for name in sorted(levels_gained)]
            return "relax", ", ".join(parts)
        if gained or levels_lost:
            parts = [f"{gained} findings appear"] if gained else []
            parts += [f"fewer groups pass {name}" for name in sorted(levels_lost)]
            return "tighten", ", ".join(parts)
        return "neutral", "no effect on base or head code"


class Comparer:
    def __init__(
        self,
        scans: Scans,
        base_ledger: LedgerFile,
        head_ledger: LedgerFile,
        base_policy: RawPolicy,
        head_policy: RawPolicy,
        touched_modules: set[str],
        renames: Renames,
        touched_paths: frozenset[str] = frozenset(),
        retargets: Retargets | None = None,
    ) -> None:
        self.scans = scans
        self.base_ledger = base_ledger
        self.head_ledger = head_ledger
        self.base_policy = base_policy
        self.head_policy = head_policy
        self.touched_modules = touched_modules
        self.renames = renames
        self.touched_paths = touched_paths
        self.retargets = retargets

    def report(self) -> CompareReport:
        report = CompareReport(
            reference=self.reference_name(),
            base_failure=self.scans.base_failure,
            base_not_judged=self.scans.base_not_judged,
            base_source=self.scans.base_source,
            base_from_store=self.scans.base_from_store,
        )
        self.findings(report)
        self.ledger_lines(report)
        self.touched(report)
        report.policy = self.policy_changes()
        self.triples(report)
        self.growth(report)
        self.incomplete(report)
        report.base_note = self.base_note()
        return report

    def base_note(self) -> str:
        if self.scans.base is not None or self.scans.base_failure:
            return ""
        return BASE_PREDATES

    def reference(self) -> ScanSummary | None:
        """Base code under base policy when the base engine ran, else under the head policy."""
        return self.scans.base or self.scans.base_head

    def reference_name(self) -> str:
        if self.scans.base is not None:
            return "base code under the base policy"
        if self.scans.base_head is not None:
            return "base code under the head policy (the base has no hoglint scan)"
        return ""

    def findings(self, report: CompareReport) -> None:
        reference = self.reference()
        if reference is None:
            return
        head, before = self.scans.head.finding_keys(), reference.finding_keys()
        report.resolved = sorted(before - head)
        report.new = sorted(head - before)

    def ledger_lines(self, report: CompareReport) -> None:
        base, head = self.base_ledger.lines, self.head_ledger.lines
        added = [(key, head[key] - base.get(key, 0)) for key in sorted(head) if head[key] > base.get(key, 0)]
        removed = [(key, base[key] - head.get(key, 0)) for key in sorted(base) if base[key] > head.get(key, 0)]
        growth = self.scans.head.growth
        # A removed line's module may be gone from the head, so the base scan knows its labels.
        base_labels = self.scans.base.labels if self.scans.base is not None else {}
        labels = {name: {**base_labels.get(name, {}), **values} for name, values in self.scans.head.labels.items()}
        unmatched_removed = list(removed)
        for key, count in added:
            gkey = growth_key(key, growth, labels)
            partner = next(
                (r for r in unmatched_removed if growth_key(r[0], growth, labels) == gkey and r[1] == count), None
            )
            if gkey is not None and partner is not None:
                unmatched_removed.remove(partner)
                report.swaps.append(Swap(gkey, partner[0], key, count))
                continue
            report.ledger_added.append((key, count))
        report.ledger_removed = unmatched_removed

    def touched(self, report: CompareReport) -> None:
        if not self.touched_modules:
            return
        for key, count in sorted(self.head_ledger.lines.items()):
            if any(column in self.touched_modules for column in key[1]):
                report.touched_debt.append((key, count))

    def policy_changes(self) -> list[PolicyChange]:
        before = policy_entries(self.base_policy)
        after = policy_entries(self.head_policy)
        evidence = None
        if self.scans.base is not None and self.scans.base_head is not None and self.scans.head_base is not None:
            evidence = Evidence()
            evidence.add(self.scans.base, self.scans.base_head)
            evidence.add(self.scans.head_base, self.scans.head)
        classifier = PolicyClassifier(evidence)
        out = []
        for entry in sorted(set(before) | set(after)):
            if before.get(entry) == after.get(entry):
                continue
            change = "added" if entry not in before else "removed" if entry not in after else "changed"
            label, why = classifier.label(entry, change)
            out.append(PolicyChange(entry, change, label, why))
        return out

    def triples(self, report: CompareReport) -> None:
        reference = self.reference()
        if reference is None:
            return
        report.new_triples = sorted(self.scans.head.triples - reference.triples)

    def growth(self, report: CompareReport) -> None:
        if self.scans.base_failure:
            report.growth = GrowthResult(skipped="the base engine could not run, so growth is unknown")
            return
        if self.scans.base is None or self.scans.head_base is None:
            report.growth = GrowthResult(skipped="the base commit predates hoglint")
            return
        check = AttributionCheck(
            self.scans.base, self.scans.head_base, self.scans.head, self.renames, self.touched_paths, self.retargets
        )
        try:
            report.growth = check.run()
            report.moved = check.moved(report.growth)
        except EngineError as error:
            # head_base is the base engine's scan of the head: it cannot judge growth (exit 3).
            report.base_failure = str(error)
            report.base_not_judged = True
            report.growth = GrowthResult(skipped="the base engine's scan of the head cannot judge moves")

    def incomplete(self, report: CompareReport) -> None:
        reference = self.reference()
        labels = attribute(self.scans.head.obligations(), reference.obligations() if reference else {})
        base, base_head = self.scans.base, self.scans.base_head
        if base is not None and base_head is not None:
            # A blocking unknown that base code has under the head's engine and policy is old code
            # the change to the engine or policy now reads. It still blocks.
            labels = expose(labels, base_head.obligations())
            report.exposed_causes = base.envelope.causes(base_head.envelope)
        report.labels = labels
