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
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass, field

from hoglint.ledger.envelope import EngineError
from hoglint.ledger.file import LineChange, LineKey, is_level_line, render_key
from hoglint.ledger.records import FindingRecord, IncompleteRecord
from hoglint.ledger.removals import RemovalHit, RemovalResult
from hoglint.ledger.scan import ScanSummary
from hoglint.model import FindingStatus, IncompleteCause
from hoglint.report import PAGE, Attributed, CheckReport, Policy, Problem, ReadTimeOwners, View, plural

HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
DEBT_SHOWN = 10
CLEAN = "hoglint: no new problems on your staged lines."
COULD_NOT_JUDGE = (
    "hoglint: a part of hoglint failed on code that this commit changes, so it could not judge that code. "
    "The commit continues. CI runs the full check."
)
OUTSIDE = "{counted} outside your staged lines will fail CI; run `hoglint check --index` to see them."
ADVISORY = (
    "hoglint (advisory, does not block) {rule} at {place}: {message}. "
    "CI records it. `hoglint explain {rule}` says what it reports."
)
DEBT = (
    "Existing ledger debt on a line you changed. It does not block. Fix it if the repair fits this change; "
    "do not turn this commit into a cleanup sweep. After a fix run `hoglint ledger shrink` and stage {ledger}. "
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


@dataclass(frozen=False, slots=True)
class StagedLines:
    """What a commit changes, per file: the lines it adds or edits (new side), the lines it
    removes or edits (old side), and the files it adds, deletes and renames away."""

    added: dict[str, set[int]] = field(default_factory=dict)
    removed: dict[str, set[int]] = field(default_factory=dict)
    new_files: set[str] = field(default_factory=set)
    deleted_files: set[str] = field(default_factory=set)
    renamed_from: set[str] = field(default_factory=set)
    paths: set[str] = field(default_factory=set)

    @staticmethod
    def read(repo: os.PathLike[str], head_tree: str, tree: str) -> StagedLines:
        """The diff of `head_tree` (the empty tree when HEAD has none) against `tree`. Plumbing
        reads no porcelain diff config, and `-z` keeps every path as git stores it."""
        base = head_tree or git_bytes(repo, "hash-object", "-t", "tree", "--stdin").decode().strip()
        # `--text`: a `binary` or `-diff` attribute would hide the hunks of a source file.
        flags = [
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
        ]
        return StagedLines.parse(git_bytes(repo, "diff-tree", *flags, base, tree))

    @staticmethod
    def parse(output: bytes) -> StagedLines:
        """The raw records come first, NUL-separated (`:<modes> <ids> <status>`, then one path, or
        two for a rename or copy); the patch follows in the same order, one `diff --git` section
        per record. Paths are read from the records only; the patch gives the hunks."""
        staged = StagedLines()
        files: list[tuple[str, str]] = []
        fields = output.split(b"\0")
        at = 0
        while at < len(fields) and fields[at].startswith(b":"):
            status = fields[at].split(b" ")[-1][:1].decode()
            old = new = os.fsdecode(fields[at + 1])
            at += 2
            if status in "RC":
                new = os.fsdecode(fields[at])
                at += 1
            if status == "A":
                staged.new_files.add(new)
            elif status == "D":
                staged.deleted_files.add(old)
            elif status == "R":
                staged.renamed_from.add(old)
            staged.paths.update((old, new))
            files.append((old, new))
            if status == "T":
                # git prints a type change (a file to a symlink, say) as a delete and an add.
                files.append((old, new))
        staged.read_hunks(b"\0".join(fields[at:]).lstrip(b"\0"), files)
        return staged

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

    def stages(self, paths: Iterable[str]) -> bool:
        return not self.paths.isdisjoint(paths)


def git_bytes(repo: os.PathLike[str], *args: str) -> bytes:
    command = ["git", "-C", os.fspath(repo), *args]
    return subprocess.run(command, capture_output=True, check=True, input=b"").stdout


def caused_stale(summary: ScanSummary, head: ScanSummary, staged: StagedLines) -> frozenset[LineKey]:
    """The stale ledger lines of findings that this commit fixed: HEAD's scan, under the run's
    policy, counts more of the line than the run does. A line whose code at HEAD sits in a file
    the commit renames is left out: a move asks for `--write-ledger`, and CI judges it."""
    equality = summary.equality
    stale = [diff.key for diff in equality.stale if not is_level_line(diff.key)] if equality is not None else []
    if not stale:
        return frozenset()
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
        self.program = view.program

    # ── scope ──

    def module_is_new(self, modules: Iterable[str]) -> bool:
        return any(self.summary.modules.get(module, "") in self.staged.new_files for module in modules)

    def places(self, finding: FindingRecord) -> list[tuple[str, int]]:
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
        if item.path:
            return self.staged.on_line(item.path, item.line)
        return self.module_is_new(item.subjects)

    def owns_hit(self, hit: RemovalHit) -> bool:
        return self.staged.on_line(hit.row.path, hit.row.line)

    def stages(self, path: str) -> bool:
        return self.staged.stages([path])

    # ── rows and problems ──

    def blocking(self) -> list[FindingRecord]:
        return [finding for finding in self.violations() if self.owns(finding)]

    def unknowns_owned(self, owned: bool) -> list[tuple[IncompleteRecord, str]]:
        return [(item, cause) for item, cause in self.blocking_unknowns() if self.owns_unknown(item) == owned]

    def split_problems(self) -> tuple[list[Problem], list[Problem]]:
        """The problems the commit owns, and the ones it does not, which only count."""
        equality = self.summary.equality
        stale = [diff for diff in equality.stale if not is_level_line(diff.key)] if equality is not None else []
        hits = self.removals.hits if self.removals is not None else []
        ledger_staged = self.stages(self.policy.ledger)
        exceptions = self.exception_problems()
        owned = [
            *self.unknown_problems(self.unknowns_owned(True)),
            *self.hit_problems([hit for hit in hits if self.owns_hit(hit)]),
            *self.missing_record_problems(),
            *(self.header_problems() if ledger_staged else []),
            *self.stale_problems([diff for diff in stale if diff.key in self.caused]),
            *self.growth_problems(),
            *(exceptions if self.stages(self.policy.exceptions) else []),
        ]
        others = [
            *self.unknown_problems(self.unknowns_owned(False)),
            *self.hit_problems([hit for hit in hits if not self.owns_hit(hit)]),
            *([] if ledger_staged else self.header_problems()),
            *self.moved_problems(self.moved_findings()),
            *self.stale_problems([diff for diff in stale if diff.key not in self.caused]),
            *self.lost_level_problems(),
            *self.new_level_problems(),
            *([] if self.stages(self.policy.exceptions) else exceptions),
            *self.claim_problems(),
        ]
        return owned, others

    def only_hoglint_failed(self, owned: list[Problem]) -> bool:
        """Whether every problem the commit owns is code that a part of hoglint failed on."""
        unknowns = self.unknowns_owned(True)
        extractor = IncompleteCause.EXTRACTOR.value
        return (
            bool(unknowns)
            and len(owned) == len(self.unknown_problems(unknowns))
            and all(cause == extractor for _, cause in unknowns)
        )

    # ── exit code ──

    def exit_code(self) -> int:
        """2 for an unknown on a staged line, 1 for a finding or a problem the commit owns, 3 when
        the only one is code that a part of hoglint failed on, else 0."""
        owned, _ = self.split_problems()
        if any(cause != IncompleteCause.EXTRACTOR.value for _, cause in self.unknowns_owned(True)):
            return 2
        if self.only_hoglint_failed(owned) and not self.blocking():
            return 3
        return 1 if self.blocking() or owned else 0

    # ── words ──

    def advisory_lines(self) -> list[str]:
        out = []
        for finding in self.advisory():
            if not self.owns(finding):
                continue
            shown = finding.shown
            module = finding.subjects[0] if finding.subjects else ""
            place = f"{shown.path}:{shown.line}" if shown is not None and shown.path else module
            message = shown.message if shown is not None else " ".join(finding.identity)
            out.append(ADVISORY.format(rule=finding.rule, place=place, message=message))
        return out

    def debt_lines(self) -> list[str]:
        """Accepted findings with a place on a changed line, one row each at its first such place,
        cut at `DEBT_SHOWN`."""
        rows = []
        for finding in self.summary.findings.with_status(FindingStatus.ACCEPTED):
            places = sorted(place for place in self.places(finding) if place[1] > 0 and self.staged.on_line(*place))
            if places:
                path, line = places[0]
                identity = render_key(finding.key).replace("\t", " ")
                rows.append((path, line, f"  {path}:{line}: {identity}. See `hoglint explain {finding.rule}`."))
        if not rows:
            return []
        shown = [row for _, _, row in sorted(set(rows))]
        more = [f"  and {len(shown) - DEBT_SHOWN} more"] if len(shown) > DEBT_SHOWN else []
        return [DEBT.format(ledger=self.policy.ledger), *shown[:DEBT_SHOWN], *more]

    def outside_line(self, findings: int, problems: int) -> list[str]:
        parts = [plural(findings, "finding")] if findings else []
        parts += [plural(problems, "other problem")] if problems else []
        return [OUTSIDE.format(counted=" and ".join(parts))] if parts else []

    def render(self) -> str:
        """The verdict, what blocks in full, then what does not block: advisory rows, the debt on
        changed lines and the count of what CI judges."""
        blocking = self.blocking()
        owned, others = self.split_problems()
        if self.only_hoglint_failed(owned) and not blocking:
            out = [COULD_NOT_JUDGE, ""]
        elif blocking or owned:
            out = [self.verdict(blocking, owned)]
            if blocking:
                out.extend(self.by_rule(blocking))
            out.extend([self.guard(), ""])
        else:
            out = [CLEAN]
        for problem in owned:
            out.extend([*problem.render(), ""])
        explained: set[str] = set()
        for finding in blocking:
            out.extend([*self.finding_block(finding, full=finding.rule not in explained), ""])
            explained.add(finding.rule)
        out.extend(self.advisory_lines())
        out.extend(self.debt_lines())
        out.extend(self.outside_line(len(self.violations()) - len(blocking), len(others)))
        out.extend(self.notes())
        if blocking or owned:
            out.append(PAGE)
        return runnable("\n".join(out).strip("\n"), self.program) + "\n"


def runnable(text: str, program: str) -> str:
    """The hints name `hoglint`, which a hook that found hoglint off PATH cannot run, so they name
    the command that ran instead."""
    if program == "hoglint":
        return text
    return text.replace("see: hoglint ", f"see: {program} ").replace("`hoglint ", f"`{program} ")
