"""`check --index --lines`: the hook's line scope.

A commit owns a row only when the row has a place on a line the commit adds or edits, or in a file
it adds. The lines come from git's diff of HEAD's tree against the staged tree the scan read, at
zero context with rename detection, so a file that only moved owns none of its rows. A row of a
blocking rule with no such place, and a problem the commit did not cause, does not block: one line
counts them, because CI judges them. Accepted debt on a changed line is listed and never blocks.
The exit codes stay the hook's: 0 and 3 let the commit continue, 1 and 2 stop it.
"""

from __future__ import annotations

import os
import re
import datetime
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any

from hoglint.ledger.envelope import EngineError
from hoglint.ledger.equality import LineDiff
from hoglint.ledger.file import LineChange, LineKey, render_key
from hoglint.ledger.listing import SOURCE_SUFFIXES, TreeListing, git_bytes
from hoglint.ledger.records import FindingRecord, IncompleteRecord
from hoglint.ledger.removals import RemovalHit, RemovalResult
from hoglint.ledger.scan import ScanSummary
from hoglint.model import FindingStatus, IncompleteCause, IncompleteKind
from hoglint.report import PAGE, Attributed, CheckReport, Policy, Problem, ReadTimeOwners, View, plural

# `--text`: a `binary` or `-diff` attribute would hide the hunks of a source file.
PATCH_FLAGS = (
    "-r",
    "-M",
    "-z",
    "--raw",
    "-p",
    "--text",
    "-U0",
    "--inter-hunk-context=0",
    "--no-color",
    "--no-ext-diff",
)
# The bytes of paths one `diff-tree` gets, well under the smallest command line limit.
PATHSPEC_BYTES = 100_000
HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
DEBT_SHOWN = 10
CLEAN = "hoglint: no new problems on your staged lines."
COULD_NOT_JUDGE = (
    "hoglint: a part of hoglint failed on code that this commit changes, so it could not judge that code. "
    "The commit continues. CI runs the full check."
)
OUTSIDE = "{counted} outside your staged lines will fail CI; run `{program} check --index` to see them."
ADVISORY = (
    "hoglint (advisory, does not block) {rule} at {place}: {message}. "
    "CI records it. `{program} explain {rule}` says what it reports."
)
DEBT = (
    "Existing ledger debt on a line you changed. It does not block. Fix it if the repair fits this change; "
    "do not turn this commit into a cleanup sweep. After a fix run `{program} ledger shrink` and stage {ledger}. "
    "Never add ledger lines or exceptions to silence this."
)
UNJUDGED_CONFIG = (
    "hoglint did not judge this commit: the config has an error that this commit does not stage. "
    "The commit continues. CI runs the full check."
)


def line_range(start: bytes, count: bytes | None) -> range:
    """The lines one side of a hunk header names; none when the side has no line."""
    size = 1 if count is None else int(count)
    return range(int(start), int(start) + size)


def pathspec_chunks(pairs: list[tuple[str, str]]) -> Iterator[list[str]]:
    """The paths of `pairs`, in chunks that each fit a command line; a rename's two paths share
    a chunk, so git finds the same rename again."""
    chunk: list[str] = []
    size = 0
    for pair in dict.fromkeys(pairs):
        paths = list(dict.fromkeys(pair))
        cost = sum(len(os.fsencode(path)) + 1 for path in paths)
        if chunk and size + cost > PATHSPEC_BYTES:
            yield chunk
            chunk, size = [], 0
        chunk.extend(paths)
        size += cost
    if chunk:
        yield chunk


def place_of(path: str, line: int) -> str:
    return f"{path}:{line}"


@dataclass(slots=True)
class StagedLines:
    """What a commit changes, per file: the lines it adds or edits (new side), the lines it
    removes or edits (old side), and the files it adds, deletes and renames away."""

    added: dict[str, set[int]] = field(default_factory=dict)
    removed: dict[str, set[int]] = field(default_factory=dict)
    new_files: set[str] = field(default_factory=set)
    deleted_files: set[str] = field(default_factory=set)
    renamed_from: set[str] = field(default_factory=set)
    paths: set[str] = field(default_factory=set)
    pairs: list[tuple[str, str]] = field(default_factory=list)

    @staticmethod
    def files(repo: Path, head_tree: str, tree: str) -> StagedLines:
        """The files the diff of `head_tree` against `tree` adds, deletes, renames and changes,
        with no lines; with no HEAD tree, every file of `tree` is new. Plumbing reads no porcelain
        diff config, and `-z` keeps every path as git stores it."""
        if not head_tree:
            paths = set(TreeListing.of(repo, tree).paths)
            return StagedLines(new_files=set(paths), paths=paths)
        staged = StagedLines()
        staged.read_records(git_bytes(repo, "diff-tree", "-r", "-M", "-z", "--raw", head_tree, tree).split(b"\0"))
        return staged

    @staticmethod
    def read(repo: Path, head_tree: str, tree: str, policy_paths: Iterable[str] = ()) -> StagedLines:
        """`files`, with the lines of each file that can hold a place of a row: a source file,
        or a file of the policy. The patch of any other file, a large binary say, is never read."""
        staged = StagedLines.files(repo, head_tree, tree)
        policy = set(policy_paths)
        wanted = [
            pair for pair in staged.pairs if any(path.endswith(SOURCE_SUFFIXES) or path in policy for path in pair)
        ]
        for chunk in pathspec_chunks(wanted):
            staged.read_lines(
                git_bytes(repo, "--literal-pathspecs", "diff-tree", *PATCH_FLAGS, head_tree, tree, "--", *chunk)
            )
        return staged

    def read_records(self, fields: list[bytes]) -> int:
        """Reads the raw records (`:<modes> <ids> <status>`, then one path, or two for a rename or
        copy) at the start of NUL-separated `fields`, and returns where they end. Each record's
        (old, new) pair is listed once per patch section git prints for it."""
        at = 0
        while at < len(fields) and fields[at].startswith(b":"):
            status = fields[at].split(b" ")[-1][:1].decode()
            old = new = os.fsdecode(fields[at + 1])
            at += 2
            if status in "RC":
                new = os.fsdecode(fields[at])
                at += 1
            if status == "A":
                self.new_files.add(new)
            elif status == "D":
                self.deleted_files.add(old)
            elif status == "R":
                self.renamed_from.add(old)
            self.paths.update((old, new))
            self.pairs.append((old, new))
            if status == "T":
                # git prints a type change (a file to a symlink, say) as a delete and an add: two
                # patch sections for one record, so the file is listed twice.
                self.pairs.append((old, new))
        return at

    def read_lines(self, output: bytes) -> None:
        """The lines of one `diff-tree --raw -p` output: its raw records come first, then the
        patch in the same order, one `diff --git` section per record. Paths are read from the
        records only; the patch gives the hunks."""
        part = StagedLines()
        fields = output.split(b"\0")
        at = part.read_records(fields)
        part.read_hunks(b"\0".join(fields[at:]).lstrip(b"\0"), part.pairs)
        for path, lines in part.added.items():
            self.added.setdefault(path, set()).update(lines)
        for path, lines in part.removed.items():
            self.removed.setdefault(path, set()).update(lines)

    def read_hunks(self, patch: bytes, files: list[tuple[str, str]]) -> None:
        """Each hunk's lines, by the file of its section. Inside a hunk every line is content,
        even one that looks like a header, so the hunk's counts say where it ends."""
        section = -1
        old_left = new_left = 0
        for line in patch.split(b"\n"):
            if old_left or new_left:
                if line.startswith(b"-"):
                    old_left -= 1
                elif line.startswith(b"+"):
                    new_left -= 1
                continue
            if line.startswith(b"diff --git "):
                section += 1
                continue
            hunk = HUNK.match(line)
            if hunk is None:
                continue
            if section < 0 or section >= len(files):
                raise EngineError("git's staged diff has more sections than files, so hoglint cannot read its lines")
            old, new = files[section]
            removed, added = line_range(hunk[1], hunk[2]), line_range(hunk[3], hunk[4])
            self.removed.setdefault(old, set()).update(removed if int(hunk[1]) else ())
            self.added.setdefault(new, set()).update(added if int(hunk[3]) else ())
            old_left, new_left = len(removed), len(added)
        if section != len(files) - 1:
            raise EngineError("git's staged diff has fewer sections than files, so hoglint cannot read its lines")

    def on_line(self, path: str, line: int) -> bool:
        """Whether a place is on a line the commit adds or edits; any place in a new file is."""
        return path in self.new_files or (line > 0 and line in self.added.get(path, ()))

    def changes_file(self, path: str) -> bool:
        """Whether the commit adds the file or changes its bytes; a file that only moved or only
        changed its mode is not."""
        return path in self.new_files or bool(self.added.get(path))

    def owns_config_error(self, config_paths: Iterable[str], head_config_paths: Iterable[str]) -> bool:
        """A config error is the commit's when it stages a file of the config's `extends` chain:
        one its own tree names, or one HEAD's names (a deleted preset)."""
        return not self.paths.isdisjoint([*config_paths, *head_config_paths])


def caused_stale(summary: ScanSummary, head_scan: Callable[[], ScanSummary], staged: StagedLines) -> frozenset[LineKey]:
    """The stale ledger lines of findings that this commit fixed: HEAD's scan, under the run's
    policy, counts more of the line than the run does. A line whose code at HEAD sits in a file
    the commit renames is left out: a move asks for `--write-ledger`, and CI judges it."""
    stale = [diff.key for diff in summary.stale_findings()]
    if not stale:
        return frozenset()
    # HEAD's scan can be a full run of HEAD's tree, so it is read only when a line is stale.
    head = head_scan()
    paths = head.findings.witness_paths(frozenset(rule for rule, _ in stale))
    return frozenset(
        key
        for key in stale
        if head.lines.get(key, 0) > summary.lines.get(key, 0) and not paths.get(key, set()) & staged.renamed_from
    )


class LineReport(CheckReport):
    """What `check --index --lines` prints and its exit code. Every row in scope is printed, with
    no cut. `caused` names the stale ledger lines the commit caused."""

    def __init__(
        self,
        summary: ScanSummary,
        owners: ReadTimeOwners,
        today: datetime.date,
        policy: Policy,
        view: View,
        attributed: Attributed | None,
        grown: list[LineChange],
        moved: frozenset[LineKey],
        removals: RemovalResult | None,
        staged: StagedLines,
        caused: frozenset[LineKey],
    ) -> None:
        super().__init__(summary, owners, today, policy, view, None, attributed, grown, moved, removals)
        self.show_all = True
        self.staged = staged
        self.caused = caused

    # ── scope ──

    def module_is_new(self, modules: Iterable[str]) -> bool:
        return any(self.summary.modules.get(module, "") in self.staged.new_files for module in modules)

    def places(self, finding: FindingRecord) -> list[tuple[str, int]]:
        """(path, line) of each place of a finding: its witnesses, then where it is shown."""
        out = [(witness.path, witness.line) for witness in finding.witnesses if witness.path]
        shown = finding.shown
        if shown is not None and shown.path:
            out.append((shown.path, shown.line))
        return out

    def owns(self, finding: FindingRecord) -> bool:
        """A finding is the commit's when any of its places is on a staged line, or, with no
        place, when its module's file is new."""
        places = self.places(finding)
        if places:
            return any(self.staged.on_line(path, line) for path, line in places)
        return self.module_is_new(finding.subjects)

    def owns_unknown(self, item: IncompleteRecord) -> bool:
        if item.kind == IncompleteKind.UNREADABLE:
            # The record names the file it cannot read only in its key.
            return self.staged.changes_file(item.key)
        if item.path:
            return self.staged.on_line(item.path, item.line)
        return self.module_is_new(item.subjects)

    # ── rows and problems ──

    @cached_property
    def findings(self) -> tuple[list[FindingRecord], list[FindingRecord]]:
        """The new findings the commit owns, which block, and the rest, which only count."""
        blocking: list[FindingRecord] = []
        outside: list[FindingRecord] = []
        for finding in self.violations():
            (blocking if self.owns(finding) else outside).append(finding)
        return blocking, outside

    @cached_property
    def unknowns_split(self) -> tuple[list[tuple[IncompleteRecord, str]], list[tuple[IncompleteRecord, str]]]:
        """The blocking unknowns the commit owns, and the rest."""
        owned: list[tuple[IncompleteRecord, str]] = []
        others: list[tuple[IncompleteRecord, str]] = []
        for item, cause in self.blocking_unknowns():
            (owned if self.owns_unknown(item) else others).append((item, cause))
        return owned, others

    @cached_property
    def problems_split(self) -> tuple[list[Problem], list[Problem]]:
        """The problems the commit owns, and the ones it does not, which only count."""
        owned_hits: list[RemovalHit] = []
        other_hits: list[RemovalHit] = []
        for hit in self.removals.hits if self.removals is not None else []:
            (owned_hits if self.staged.on_line(hit.row.path, hit.row.line) else other_hits).append(hit)
        caused: list[LineDiff] = []
        uncaused: list[LineDiff] = []
        for diff in self.summary.stale_findings():
            (caused if diff.key in self.caused else uncaused).append(diff)
        ledger_staged = self.policy.ledger in self.staged.paths
        exceptions_staged = self.policy.exceptions in self.staged.paths
        headers = self.header_problems()
        exceptions = self.exception_problems()
        owned_unknowns, other_unknowns = self.unknowns_split
        owned = [
            *self.unknown_problems(owned_unknowns),
            *self.hit_problems(owned_hits),
            *self.missing_record_problems(),
            *(headers if ledger_staged else []),
            *self.stale_problems(caused),
            *self.growth_problems(),
            *(exceptions if exceptions_staged else []),
        ]
        others = [
            *self.unknown_problems(other_unknowns),
            *self.hit_problems(other_hits),
            *([] if ledger_staged else headers),
            *self.moved_problems(self.moved_findings()),
            *self.stale_problems(uncaused),
            *self.lost_level_problems(),
            *self.new_level_problems(),
            *([] if exceptions_staged else exceptions),
            *self.claim_problems(),
        ]
        return owned, others

    @staticmethod
    def hoglint_failed(item: IncompleteRecord, cause: str) -> bool:
        """Whether a part of hoglint failed on the code. A file hoglint cannot read carries the
        same cause, but the fault is in the file the commit stages."""
        return cause == IncompleteCause.EXTRACTOR.value and item.kind != IncompleteKind.UNREADABLE

    def only_hoglint_failed(self) -> bool:
        """Whether every problem the commit owns is code that a part of hoglint failed on."""
        unknowns, _ = self.unknowns_split
        owned, _ = self.problems_split
        return (
            bool(unknowns)
            and len(owned) == len(self.unknown_problems(unknowns))
            and all(self.hoglint_failed(item, cause) for item, cause in unknowns)
        )

    # ── exit code ──

    def exit_code(self) -> int:
        """2 for an unknown on a staged line, 1 for a finding or a problem the commit owns, 3 when
        the only one is code that a part of hoglint failed on, else 0."""
        blocking, _ = self.findings
        owned, _ = self.problems_split
        unknowns, _ = self.unknowns_split
        if not all(self.hoglint_failed(item, cause) for item, cause in unknowns):
            return 2
        if self.only_hoglint_failed() and not blocking:
            return 3
        return 1 if blocking or owned else 0

    # ── words ──

    def advisory_lines(self) -> list[str]:
        out = []
        for finding in self.advisory():
            if not self.owns(finding):
                continue
            shown = finding.shown
            module = finding.subjects[0] if finding.subjects else ""
            place = place_of(shown.path, shown.line) if shown is not None and shown.path else module
            message = shown.message if shown is not None else " ".join(finding.identity)
            out.append(ADVISORY.format(rule=finding.rule, place=place, message=message, program=self.program))
        return out

    @cached_property
    def debt(self) -> list[tuple[str, int, FindingRecord]]:
        """Accepted findings with a place on a changed line, each at its first such place, by
        place; one row per ledger line and place."""
        rows: dict[tuple[str, int, str], FindingRecord] = {}
        on_line = self.staged.on_line
        for finding in self.summary.findings.placed(FindingStatus.ACCEPTED, on_line):
            places = sorted(place for place in self.places(finding) if place[1] > 0 and on_line(*place))
            if places:
                path, line = places[0]
                rows.setdefault((path, line, render_key(finding.key)), finding)
        return [(path, line, finding) for (path, line, _), finding in sorted(rows.items())]

    def debt_lines(self) -> list[str]:
        """The debt on changed lines, one row each, cut at `DEBT_SHOWN`."""
        if not self.debt:
            return []
        shown = []
        for path, line, finding in self.debt:
            identity = render_key(finding.key).replace("\t", " ")
            shown.append(f"  {place_of(path, line)}: {identity}. See `{self.program} explain {finding.rule}`.")
        more = [f"  and {len(shown) - DEBT_SHOWN} more"] if len(shown) > DEBT_SHOWN else []
        return [self.debt_advice(), *shown[:DEBT_SHOWN], *more]

    def debt_advice(self) -> str:
        return DEBT.format(ledger=self.policy.ledger, program=self.program)

    def outside_line(self, findings: int, problems: int) -> list[str]:
        parts = [plural(findings, "finding")] if findings else []
        parts += [plural(problems, "other problem")] if problems else []
        if not parts:
            return []
        return [OUTSIDE.format(counted=" and ".join(parts), program=self.program)]

    def headline_line(self) -> str:
        blocking, _ = self.findings
        owned, _ = self.problems_split
        if self.only_hoglint_failed() and not blocking:
            return COULD_NOT_JUDGE
        if blocking or owned:
            return self.verdict(blocking, owned)
        return CLEAN

    def render(self) -> str:
        """The verdict, what blocks in full, then what does not block: advisory rows, the debt on
        changed lines and the count of what CI judges."""
        blocking, outside = self.findings
        owned, others = self.problems_split
        out = [self.headline_line()]
        if self.only_hoglint_failed() and not blocking:
            out.append("")
        elif blocking or owned:
            if blocking:
                out.extend(self.by_rule(blocking))
            out.extend([self.guard(), ""])
        for problem in owned:
            out.extend([*self.problem_lines(problem), ""])
        explained: set[str] = set()
        for finding in blocking:
            out.extend([*self.finding_block(finding, full=finding.rule not in explained), ""])
            explained.add(finding.rule)
        out.extend(self.advisory_lines())
        out.extend(self.debt_lines())
        out.extend(self.outside_line(len(outside), len(others)))
        out.extend(self.notes())
        if blocking or owned:
            out.append(PAGE)
        return "\n".join(out).strip("\n") + "\n"

    # ── JSON ──

    def blocks(self, finding: FindingRecord) -> bool:
        return self.owns(finding)

    def staged_of(self, finding: FindingRecord) -> bool | None:
        return self.owns(finding)

    @cached_property
    def judged(self) -> bool:
        """False when the run exits 3: all the commit owns is code a part of hoglint failed on,
        so nothing it owns blocks."""
        blocking, _ = self.findings
        return bool(blocking) or not self.only_hoglint_failed()

    @cached_property
    def owned_unknowns(self) -> set[int]:
        owned, _ = self.unknowns_split
        return {id(item) for item, _ in owned}

    def unknown_blocks(self, item: IncompleteRecord, cause: str) -> bool:
        return self.judged and id(item) in self.owned_unknowns

    def unknown_staged(self, item: IncompleteRecord) -> bool | None:
        return self.owns_unknown(item)

    def json_problems(self) -> list[tuple[Problem, bool]]:
        owned, others = self.problems_split
        return [*((problem, self.judged) for problem in owned), *((problem, False) for problem in others)]

    def lines_json(self) -> dict[str, Any] | None:
        """What the line scope adds: the count of what CI judges, and the debt on changed lines,
        each row at its first changed place, none cut."""
        _, outside = self.findings
        _, others = self.problems_split
        debt = []
        for path, line, finding in self.debt:
            row = self.finding_json(finding, FindingStatus.ACCEPTED.value, False)
            debt.append({**row, "path": path, "line": line, "staged": True})
        text = self.outside_line(len(outside), len(others))
        return {
            "outside": {"findings": len(outside), "problems": len(others), "text": text[0] if text else None},
            "debt": debt,
            "debt_advice": self.debt_advice(),
        }
