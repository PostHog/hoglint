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
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any, Protocol

from hoglint.ledger.envelope import EngineError
from hoglint.ledger.equality import LineDiff
from hoglint.ledger.file import (
    LedgerFile,
    LineChange,
    LineKey,
    change_row,
    grown_lines,
    is_level_line,
    is_removal_line,
    render_key,
    shrunk_lines,
)
from hoglint.ledger.listing import DELETED_MODE, SOURCE_SUFFIXES, SUBMODULE_MODE, TreeListing, git_bytes
from hoglint.ledger.obligations import Attribution
from hoglint.ledger.records import FindingIndex, FindingRecord, IncompleteRecord, StoredFindings
from hoglint.ledger.removals import RemovalHit, RemovalResult
from hoglint.ledger.scan import ScanSummary
from hoglint.model import FindingStatus, IncompleteCause, IncompleteKind
from hoglint.native.labels import ModuleOwners
from hoglint.output import LINE_REPORT_FORMAT, LINE_SCOPE_FORMAT
from hoglint.report import (
    PAGE,
    Attributed,
    CheckReport,
    Policy,
    Problem,
    ReadTimeOwners,
    View,
    key_json,
    plural,
    problem_count,
    pronoun,
    row_order,
)
from hoglint.rules.exceptions import ExceptionEntry, ExceptionsFile
from hoglint.rules.page import SAFETY_LABELS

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
# The line that counts what CI judges off the staged lines: one lead-in, then what to do. Each
# template takes the same fields.
OUTSIDE_LEAD = "{counted} outside your staged lines will fail CI"
OUTSIDE = OUTSIDE_LEAD + "; run `{program} check --index` to see {them}."
# Everything outside the staged lines is findings that moved: one command records the new places.
OUTSIDE_MOVED = (
    OUTSIDE_LEAD + ": findings moved, and {ledger} records their old place. "
    "Run `{program} check --write-ledger`, then stage {ledger}."
)
# A row outside the staged lines that HEAD does not have: a change on a staged line can break code
# on a line the commit does not touch, such as an untouched caller of a name an export stops handing out.
OUTSIDE_CAUSED = (
    OUTSIDE_LEAD + ". This commit may have caused {them}: a change on a staged line can break code on lines "
    "the commit does not change. Run `{program} check --index` to see {them}."
)
ADVISORY = (
    "hoglint (advisory, does not block) {rule} at {place}: {message}. "
    "CI records it. `{program} explain {rule}` says what it reports."
)
DEBT = (
    "Existing ledger debt on a line you changed. It does not block. Fix it if the repair fits this change; "
    "do not turn this commit into a cleanup sweep. After a fix run `{program} ledger shrink` and stage {ledger}. "
    "Never add ledger lines or exceptions to silence this."
)
# Debt on a changed line that the staged ledger itself adds (`--record-growth`): new debt, which
# the ledger growth problem blocks, not existing debt.
DEBT_RECORDED = (
    "Debt that this commit records in {ledger}, on a line you changed. It is new debt, not existing debt: "
    "the lines this change adds to {ledger} block above."
)
DEBT_MORE = "  and {count} more: `{program} check --index --lines --json` lists every row under `lines.debt`."
EXCEPTION_NOTICE = (
    "This commit {verb} {count} in {exceptions}: {entries}. It does not block: its owners review {them} in CI. "
    "An agent must not add exceptions to silence a finding; tell the person instead."
)
UNJUDGED_CONFIG = (
    "hoglint did not judge this commit: the config has an error that this commit does not stage. "
    "The commit continues. CI runs the full check."
)
STAGED_CONFIG = "hoglint: this commit is blocked: the config has an error in a file that this commit stages."
STAGED_CONFIG_WAYS = (
    ("care", "Correct the error at the place it names, then stage the file."),
    ("person", "If you did not change the file, stop and tell the person."),
)
# A config error that the staged code causes: HEAD's tree under the same policy does not have it.
STAGED_CODE_CONFIG = (
    "hoglint: this commit is blocked: the staged code gives the config an error that HEAD does not have."
)
STAGED_CODE_CONFIG_WAYS = (
    ("care", "Change the staged code at the place the error names, then stage the file."),
    ("person", "If the code must stay as it is, stop and tell the person: the config must change."),
)
DROPPED_WHY = (
    "`{program} ledger shrink` reads the working tree, not the index. With `git add -p`, a commit can stage the "
    "shrunk ledger and leave the code fix unstaged, so the ledger no longer covers code the commit still has."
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


def places_of(finding: FindingRecord) -> list[tuple[str, int]]:
    """(path, line) of each place of a finding: its witnesses, then where it is shown."""
    out = [(witness.path, witness.line) for witness in finding.witnesses if witness.path]
    shown = finding.shown
    if shown is not None and shown.path:
        out.append((shown.path, shown.line))
    return out


def first_place(places: list[tuple[str, int]]) -> str:
    if not places:
        return ""
    path, line = places[0]
    return f"{path}:{line}" if line else path


def named_targets(finding: FindingRecord) -> list[str]:
    """The names an unresolved finding reads besides its source: its identity and its witnesses'
    surfaces. Its subjects hold no destination module, so the module of a file the link lacks is
    named only here, as the last part of an unknown's key names it."""
    if not finding.unknown or len(finding.subjects) > 1:
        return []
    return [*finding.identity, *(witness.surface for witness in finding.witnesses)]


def staged_config_error(
    problems: list[str], headline: str = STAGED_CONFIG, ways: tuple[tuple[str, str], ...] = STAGED_CONFIG_WAYS
) -> str:
    """What the line scope prints for a config error the commit causes, in a file it stages or
    with the code it stages: the frame of every other block, the error, what to do and the help page."""
    listed = [f"  {SAFETY_LABELS[safety]}: {text}" for safety, text in ways]
    return "\n".join([headline, "config error:", *(f"  {problem}" for problem in problems), *listed, "", PAGE]) + "\n"


@dataclass(frozen=True)
class StagedPolicy:
    """What the commit changes in the ledger and the exceptions file against HEAD's. Each is read
    only when the commit stages the file, so a commit that stages neither reads nothing more.
    `ledger_added` and `exceptions_removed` are counts, as only the JSON reads them; `ledger_removed`
    holds (key, HEAD's count, the staged count). `widened` holds the indexes of the added entries
    that drop a match column of a HEAD entry."""

    ledger_added: int = 0
    ledger_removed: tuple[LineChange, ...] = ()
    exceptions_added: tuple[ExceptionEntry, ...] = ()
    exceptions_removed: int = 0
    widened: frozenset[int] = frozenset()

    @staticmethod
    def of(
        head_ledger: LedgerFile | None,
        staged_ledger: LedgerFile | None,
        head_exceptions: ExceptionsFile | None,
        staged_exceptions: ExceptionsFile | None,
    ) -> StagedPolicy:
        """HEAD's file and the staged one, each pair None when the commit does not stage that file.
        Every ledger line kind counts. An exception entry with no equal `key()` on the other side
        is added or removed."""
        ledger_added = 0
        ledger_removed: tuple[LineChange, ...] = ()
        if head_ledger is not None and staged_ledger is not None:
            # `grown_lines` counts debt only; a level line or a removal record the commit adds counts too.
            records = [
                key
                for key, count in staged_ledger.lines.items()
                if (is_level_line(key) or is_removal_line(key)) and count > head_ledger.lines.get(key, 0)
            ]
            ledger_added = len(grown_lines(head_ledger, staged_ledger)) + len(records)
            ledger_removed = tuple(shrunk_lines(head_ledger, staged_ledger))
        if head_exceptions is None or staged_exceptions is None:
            return StagedPolicy(ledger_added, ledger_removed)
        head_keys = {entry.key() for entry in head_exceptions.entries}
        staged_keys = {entry.key() for entry in staged_exceptions.entries}
        added = tuple(entry for entry in staged_exceptions.entries if entry.key() not in head_keys)
        removed = sum(1 for entry in head_exceptions.entries if entry.key() not in staged_keys)
        head_by_rule: dict[tuple[str, str], list[ExceptionEntry]] = {}
        for entry in head_exceptions.entries:
            head_by_rule.setdefault((entry.rule, entry.scope), []).append(entry)
        widened = frozenset(
            entry.index
            for entry in added
            if any(entry.widens(old) for old in head_by_rule.get((entry.rule, entry.scope), []))
        )
        return StagedPolicy(ledger_added, ledger_removed, added, removed, widened)

    @cached_property
    def dropped(self) -> dict[LineKey, tuple[int, int]]:
        """The finding lines the staged ledger removes or lowers: key -> (HEAD's count, the staged count)."""
        return {
            key: (before, after)
            for key, before, after in self.ledger_removed
            if not is_level_line(key) and not is_removal_line(key)
        }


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
    # HEAD's blob of each path HEAD holds as a file, from the records' old side (`files`).
    head_blobs: dict[str, str] = field(default_factory=dict)

    @staticmethod
    def files(repo: Path, head_tree: str, tree: str) -> StagedLines:
        """The files the diff of `head_tree` against `tree` adds, deletes, renames and changes,
        with no lines; with no HEAD tree, every file of `tree` is new. Plumbing reads no porcelain
        diff config, and `-z` keeps every path as git stores it."""
        if not head_tree:
            paths = set(TreeListing.ls_tree(repo, tree).paths)
            return StagedLines(new_files=set(paths), paths=paths)
        staged = StagedLines()
        staged.read_records(git_bytes(repo, "diff-tree", "-r", "-M", "-z", "--raw", head_tree, tree).split(b"\0"))
        return staged

    @staticmethod
    def read(
        repo: Path, head_tree: str, tree: str, policy_paths: Iterable[str] = (), files: StagedLines | None = None
    ) -> StagedLines:
        """`files`, with the lines of each file that can hold a place of a row: a source file,
        or a file of the policy. The patch of any other file, a large binary say, is never read.
        `files` is the answer of `files` when the caller asked it already; its lines are filled."""
        staged = files if files is not None else StagedLines.files(repo, head_tree, tree)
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
            meta = fields[at].split(b" ")
            status = meta[-1][:1].decode()
            old = new = os.fsdecode(fields[at + 1])
            at += 2
            if status in "RC":
                new = os.fsdecode(fields[at])
                at += 1
            # The old side is HEAD's entry at `old`: none for an add, and a gitlink is no file.
            if meta[0][1:].decode() not in (DELETED_MODE, SUBMODULE_MODE):
                self.head_blobs[old] = meta[2].decode()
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

    def module_is_new(self, modules: Iterable[str], paths: dict[str, str]) -> bool:
        """Whether the file of any of `modules` is new; `paths` maps a module to its file."""
        return any(paths.get(module, "") in self.new_files for module in modules)

    def owns_unknown(self, item: IncompleteRecord, paths: dict[str, str]) -> bool:
        """An unknown is the commit's when its place is on a staged line, or, with no place, when
        its module's file is new; a file hoglint cannot read is the commit's when it changes it."""
        if item.kind == IncompleteKind.UNREADABLE:
            # The record names the file it cannot read only in its key.
            return self.changes_file(item.key)
        if item.path:
            return self.on_line(item.path, item.line)
        return self.module_is_new(item.subjects, paths)

    def owns_finding(self, finding: FindingRecord, paths: dict[str, str]) -> bool:
        """A finding is the commit's when any of its places is on a staged line, or, with no
        place, when its module's file is new; `paths` maps a module to its file."""
        places = places_of(finding)
        if places:
            return any(self.on_line(path, line) for path, line in places)
        return self.module_is_new(finding.subjects, paths)

    def positions(self, sites: dict[str, list[tuple[int, int]]]) -> set[int]:
        return {
            at
            for path in self.new_files | self.added.keys()
            for line, at in sites.get(path, ())
            if self.on_line(path, line)
        }

    def selected(self, index: FindingIndex, modules: dict[str, str]) -> set[int]:
        ats = self.positions(index.sites)
        if self.new_files:
            for module, rows in index.unplaced.items():
                if modules.get(module, "") in self.new_files:
                    ats.update(rows)
        return ats

    def needs_head(self, summary: ScanSummary, ledger: str) -> bool:
        """Whether a line-scope run of `summary` needs HEAD's summary to decide what blocks: an
        unknown the commit owns, which only HEAD's obligations call new or inherited; a new finding
        it owns, which may only have moved; a stale ledger line, which blocks only when HEAD counts
        more of it; or the staged `ledger` file, whose growth is judged against HEAD's moves. What
        else HEAD decides does not block, so a run without it says less and judges the same."""
        if ledger in self.paths or summary.stale_findings():
            return True
        index = summary.findings.index
        if index is not None:
            if self.selected(index, summary.modules):
                return True
        elif any(
            self.owns_finding(finding, summary.modules) for finding in summary.findings.with_status(FindingStatus.NEW)
        ):
            return True
        return any(
            item.cause is IncompleteCause.INHERITED and self.owns_unknown(item, summary.modules)
            for item in summary.incomplete
        )

    def owns_config_error(self, config_paths: Iterable[str], head_config_paths: Iterable[str]) -> bool:
        """A config error is the commit's when it stages a file of the config's `extends` chain:
        one its own tree names, or one HEAD's names (a deleted preset)."""
        return not self.paths.isdisjoint([*config_paths, *head_config_paths])


@dataclass(frozen=True, slots=True)
class StaleSplit:
    """The stale ledger lines, split: those of findings the commit fixed (`caused`), those whose
    code it moved with a renamed file (`moved`), and the rest (`other`)."""

    caused: frozenset[LineKey]
    moved: frozenset[LineKey]
    other: frozenset[LineKey]


class StaleReads(Protocol):
    """The stale inputs a run may have read (the quick check's index). `paths` gives the stale
    files that `names` (modules or dotted names) read; `line` whether a ledger line's count read
    one. A row the commit owns that read one warns instead of blocking (`LineReport.doubts`)."""

    def paths(self, names: Iterable[str]) -> list[str]: ...

    def line(self, key: LineKey) -> bool: ...


class HeadCounts(Protocol):
    """Where HEAD's counts of the stale ledger lines come from: a run of HEAD's tree (`HeadRun`),
    or the quick check's index. `count` is None where the source does not know a line's count.
    `moved` keeps the lines whose rows sit at HEAD in a file the commit renames away
    (`renamed_from`): their code moved, and the commit fixed nothing."""

    def count(self, key: LineKey) -> int | None: ...

    def moved(self, keys: frozenset[LineKey], renamed_from: set[str]) -> frozenset[LineKey]: ...


@dataclass(frozen=True, slots=True)
class HeadRun:
    """HEAD's counts from HEAD's scan under the run's policy, and its witnesses' files."""

    summary: ScanSummary

    def count(self, key: LineKey) -> int | None:
        return self.summary.lines.get(key, 0)

    def moved(self, keys: frozenset[LineKey], renamed_from: set[str]) -> frozenset[LineKey]:
        if not keys or not renamed_from:
            return frozenset()
        paths = self.summary.findings.witness_paths(frozenset(rule for rule, _ in keys))
        return frozenset(key for key in keys if paths.get(key, set()) & renamed_from)


@dataclass(frozen=True, slots=True)
class LineFindings:
    """The new findings of a line-scope run: those the commit owns, which block; those off the
    staged lines that a ledger line the commit drops covered (`uncovered`), which block as one
    problem; and the rest (`outside`), which only count. `doubted` holds the ones the commit owns
    that read a stale input: they warn and do not block."""

    blocking: list[FindingRecord]
    uncovered: list[LineKey]
    outside: list[LineKey]
    doubted: list[FindingRecord] = field(default_factory=list)


class LineReport(CheckReport):
    """What `check --index --lines` prints and its exit code. Every row that blocks is printed,
    with no cut; the debt on changed lines stops at `DEBT_SHOWN` rows. `head_scan` reads HEAD's
    scan under the run's policy, None when there is no HEAD; it is read at most once, and only for
    a stale ledger line or a finding outside the staged lines. `changes` is what the commit stages
    of the ledger and the exceptions file. `head_skipped`: the run did not compute HEAD's summary,
    since nothing it owns needed it (`StagedLines.needs_head`), so the unknowns off the staged lines
    stay unattributed and are not counted, a finding off them that only moved counts as a finding,
    and none is called caused; the JSON says so."""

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
        head_scan: Callable[[], ScanSummary | None],
        changes: StagedPolicy,
        head_skipped: bool = False,
        heads: Callable[[], HeadCounts | None] | None = None,
        stale_reads: StaleReads | None = None,
    ) -> None:
        super().__init__(summary, owners, today, policy, view, None, attributed, grown, moved, removals)
        self.show_all = True
        self.staged = staged
        self.head_scan = head_scan
        # Where HEAD's counts of the stale lines come from, asked only when a line is stale: by
        # default HEAD's scan.
        self.heads = heads if heads is not None else self.head_run
        # The stale inputs the run may have read; None when it read none. What they leave in
        # doubt warns (`doubts`), in the order the report's parts are read.
        self.stale_reads = stale_reads
        self.doubts: list[dict[str, Any]] = []
        self.changes = changes
        self.head_skipped = head_skipped
        self.hook_file = view.hook_file
        self.focus_json = view.focus
        self.index = summary.findings.index

    @cached_property
    def owned_rows(self) -> set[int]:
        return self.staged.selected(self.index, self.summary.modules) if self.index else set()

    def new_count(self) -> int:
        if self.index is None:
            return super().new_count()
        return len(self.findings.blocking) + len(self.findings.outside) + len(self.findings.uncovered)

    def moved_findings(self) -> list[FindingRecord]:
        if self.index is None:
            return super().moved_findings()
        if not self.moved:
            return []
        return [
            self.index.record(self.summary.findings.rows, i)
            for i, k in self.index.new.items()
            if k in self.moved and k[0] not in self.summary.advisory
        ]

    # ── scope ──

    def module_is_new(self, modules: Iterable[str]) -> bool:
        return self.staged.module_is_new(modules, self.summary.modules)

    def places(self, finding: FindingRecord) -> list[tuple[str, int]]:
        return places_of(finding)

    def owns(self, finding: FindingRecord) -> bool:
        return self.staged.owns_finding(finding, self.summary.modules)

    def owns_unknown(self, item: IncompleteRecord) -> bool:
        return self.staged.owns_unknown(item, self.summary.modules)

    @cached_property
    def head(self) -> ScanSummary | None:
        """HEAD's scan, read on the first question that needs it; it can be a full run of HEAD's
        tree. None when the run skipped HEAD (`head_skipped`): only the wording asks then."""
        if self.head_skipped:
            return None
        return self.head_scan()

    def head_run(self) -> HeadCounts | None:
        head = self.head
        return HeadRun(head) if head is not None else None

    def doubt(self, kind: str, rule: str, place: str, stale: list[str], what: str = "") -> None:
        self.doubts.append({"kind": kind, "rule": rule, "place": place, "stale": stale, "what": what})

    def stale_paths(self, names: Iterable[str]) -> list[str]:
        """The stale files that `names` read; none when the run read nothing stale."""
        if self.stale_reads is None:
            return []
        return self.stale_reads.paths(names)

    def doubted_line(self, key: LineKey) -> bool:
        """Whether the count of a dropped line read a stale input, so the line warns and does not
        block."""
        if self.stale_reads is None or not self.stale_reads.line(key):
            return False
        self.doubt("stale-count", key[0], "", [], render_key(key))
        return True

    def doubted_finding(self, finding: FindingRecord) -> bool:
        """Whether a finding the commit owns read a stale input, so it warns and does not block."""
        stale = self.stale_paths([*finding.subjects, *named_targets(finding)])
        if not stale:
            return False
        self.doubt("finding", finding.rule, first_place(places_of(finding)), stale, " ".join(finding.identity))
        return True

    @cached_property
    def stale_split(self) -> StaleSplit:
        """A stale ledger line is the commit's when HEAD counts more of the line than the run does,
        under the run's policy: the commit fixed the finding. A line whose code at HEAD sits in a
        file the commit renames is a move: it asks for `--write-ledger`, and CI judges it. HEAD's
        counts are read only when a line is stale; with no HEAD, the commit caused none."""
        stale = frozenset(diff.key for diff in self.summary.stale_findings())
        if not stale:
            return StaleSplit(frozenset(), frozenset(), stale)
        heads = self.heads()
        if heads is None:
            return StaleSplit(frozenset(), frozenset(), stale)
        dropped: set[LineKey] = set()
        for key in stale:
            head = heads.count(key)
            if head is not None and head > self.summary.lines.get(key, 0):
                dropped.add(key)
        moved = heads.moved(frozenset(dropped), self.staged.renamed_from)
        caused = frozenset(key for key in sorted(dropped - moved) if not self.doubted_line(key))
        return StaleSplit(caused, moved, stale - caused - moved)

    # ── rows and problems ──

    @cached_property
    def findings(self) -> LineFindings:
        """The new findings, split by what the commit owns (`LineFindings`)."""
        owned: list[FindingRecord] = []
        uncovered: list[LineKey] = []
        outside: list[LineKey] = []
        if self.index is not None:
            for i, key in self.index.new.items():
                if key[0] in self.summary.advisory or key in self.moved:
                    continue
                if i in self.owned_rows:
                    owned.append(self.index.record(self.summary.findings.rows, i))
                elif key in self.changes.dropped:
                    uncovered.append(key)
                else:
                    outside.append(key)
        else:
            for finding in self.violations():
                if self.owns(finding):
                    owned.append(finding)
                elif finding.key in self.changes.dropped:
                    uncovered.append(finding.key)
                else:
                    outside.append(finding.key)
        if self.stale_reads is None:
            return LineFindings(owned, uncovered, outside)
        blocking: list[FindingRecord] = []
        doubted: list[FindingRecord] = []
        for finding in owned:
            (doubted if self.doubted_finding(finding) else blocking).append(finding)
        return LineFindings(blocking, uncovered, outside, doubted)

    @cached_property
    def unknowns_split(self) -> tuple[list[tuple[IncompleteRecord, str]], list[tuple[IncompleteRecord, str]]]:
        """The blocking unknowns the commit owns, and the rest."""
        owned: list[tuple[IncompleteRecord, str]] = []
        others: list[tuple[IncompleteRecord, str]] = []
        for item, cause in self.blocking_unknowns():
            if not self.owns_unknown(item):
                others.append((item, cause))
                continue
            stale = self.stale_paths([*item.subjects, item.key.rpartition("|")[2]])
            if stale:
                self.doubt("unknown", item.rule, item.place(), stale, item.key)
                continue
            owned.append((item, cause))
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
            (caused if diff.key in self.stale_split.caused else uncaused).append(diff)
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
            *self.dropped_problems(),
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

    def dropped_problems(self) -> list[Problem]:
        """The ledger lines the commit drops while the staged code still has their findings, as
        one problem: the commit's own ledger change uncovers them."""
        uncovered = self.findings.uncovered
        if not uncovered:
            return []
        keys = sorted(set(uncovered))
        ledger = self.policy.ledger
        lines = f"{plural(len(keys), 'line')} of {plural(len(uncovered), 'finding')}"
        rows = []
        items = []
        for key in keys:
            before, after = self.changes.dropped[key]
            scanned = self.summary.lines.get(key, 0)
            rows.append(f"dropped  {change_row((key, before, after))}, the staged code has {scanned}")
            items.append({**key_json(key), "before": before, "after": after, "scanned": scanned})
        return [
            Problem(
                "ledger-dropped",
                f"The staged {ledger} removes or lowers {lines} that the staged code still has.",
                rows=tuple(rows),
                items=tuple(items),
                why=DROPPED_WHY.format(program=self.program),
                ways=(
                    ("safe", "stage the code fix too, so the staged code no longer has the finding."),
                    ("safe", f"unstage the ledger change: `git restore --staged {ledger}`."),
                ),
            )
        ]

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
        blocking = self.findings.blocking
        owned, _ = self.problems_split
        unknowns, _ = self.unknowns_split
        if not all(self.hoglint_failed(item, cause) for item, cause in unknowns):
            return 2
        if self.only_hoglint_failed() and not blocking:
            return 3
        return 1 if blocking or owned else 0

    # ── words ──

    @cached_property
    def new_rows(self) -> tuple[StoredFindings, StoredFindings]:
        return self.summary.findings.split_new(self.summary.advisory)

    def required_findings(self) -> list[FindingRecord]:
        return list(self.new_rows[0])

    def advisory_count(self) -> int:
        return len(self.new_rows[1])

    @cached_property
    def staged_advisories(self) -> list[FindingRecord]:
        if self.index is not None:
            return [
                self.index.record(self.summary.findings.rows, i)
                for i in sorted(self.owned_rows)
                if self.index.new[i][0] in self.summary.advisory
            ]
        return self.new_rows[1].on_lines(self.staged.on_line, self.module_is_new)

    @cached_property
    def display_owners(self) -> ModuleOwners:
        if not self.hook_file:
            return self.owners
        requested = {f.owner for f in [*self.findings.blocking, *self.staged_advisories] if f.owner}
        return self.owners.for_modules(requested)

    def advisory_lines(self) -> list[str]:
        out = []
        for finding in self.staged_advisories:
            shown = finding.shown
            module = finding.subjects[0] if finding.subjects else ""
            place = place_of(shown.path, shown.line) if shown is not None and shown.path else module
            message = shown.message if shown is not None else " ".join(finding.identity)
            out.append(ADVISORY.format(rule=finding.rule, place=place, message=message, program=self.program))
        return out

    @cached_property
    def allowing(self) -> list[tuple[ExceptionEntry, int]]:
        """Each exception the commit adds or widens that allows a finding, with how many it allows.
        The count is the engine's own: the rows that entry allowed, so its scope counts too."""
        out = []
        for entry in self.changes.exceptions_added:
            count = self.summary.exceptions.allowed_by(entry.label())
            if count:
                out.append((entry, count))
        return out

    def exception_notice(self) -> str | None:
        if not self.allowing:
            return None
        widened = [entry.index in self.changes.widened for entry, _ in self.allowing]
        verb = "widens" if all(widened) else "adds or widens" if any(widened) else "adds"
        entries = ", ".join(f"{entry.label()} allows {plural(count, 'finding')}" for entry, count in self.allowing)
        return EXCEPTION_NOTICE.format(
            verb=verb,
            count=plural(len(self.allowing), "exception"),
            exceptions=self.policy.exceptions,
            entries=entries,
            them=pronoun(len(self.allowing)),
        )

    @cached_property
    def debt(self) -> list[tuple[str, int, FindingRecord]]:
        """Accepted findings with a place on a changed line, each at its first such place, by
        place; one row per ledger line and place."""
        rows: dict[tuple[str, int, str], FindingRecord] = {}
        on_line = self.staged.on_line
        index = self.index
        selected = (
            self.summary.findings.placed(FindingStatus.ACCEPTED, on_line)
            if index is None
            else [index.record(self.summary.findings.rows, i) for i in sorted(self.staged.positions(index.debt))]
        )
        for finding in selected:
            places = sorted(place for place in self.places(finding) if place[1] > 0 and on_line(*place))
            if places:
                path, line = places[0]
                rows.setdefault((path, line, render_key(finding.key)), finding)
        return [(path, line, finding) for (path, line, _), finding in sorted(rows.items())]

    @cached_property
    def debt_split(self) -> tuple[list[tuple[str, int, FindingRecord]], list[tuple[str, int, FindingRecord]]]:
        """The debt on changed lines: existing debt, and the debt whose ledger line the commit
        itself adds or raises (`--record-growth`)."""
        recorded_keys = {key for key, _, _ in self.grown}
        existing: list[tuple[str, int, FindingRecord]] = []
        recorded: list[tuple[str, int, FindingRecord]] = []
        for row in self.debt:
            _, _, finding = row
            (recorded if finding.key in recorded_keys else existing).append(row)
        return existing, recorded

    def debt_rows(self, rows: list[tuple[str, int, FindingRecord]]) -> list[str]:
        """Debt rows, cut at `DEBT_SHOWN` with a line that names the command for the rest."""
        shown = []
        for path, line, finding in rows:
            identity = render_key(finding.key).replace("\t", " ")
            shown.append(f"  {place_of(path, line)}: {identity}. See `{self.program} explain {finding.rule}`.")
        if len(shown) <= DEBT_SHOWN:
            return shown
        return [*shown[:DEBT_SHOWN], DEBT_MORE.format(count=len(shown) - DEBT_SHOWN, program=self.program)]

    def debt_advice(self) -> str:
        return DEBT.format(ledger=self.policy.ledger, program=self.program)

    def recorded_advice(self) -> str:
        return DEBT_RECORDED.format(ledger=self.policy.ledger)

    def debt_lines(self) -> list[str]:
        """The debt on changed lines: existing debt, then the debt the commit records itself."""
        existing, recorded = self.debt_split
        out = [self.debt_advice(), *self.debt_rows(existing)] if existing else []
        if recorded:
            out += [self.recorded_advice(), *self.debt_rows(recorded)]
        return out

    def only_moves(self, outside: list[LineKey], others: list[Problem]) -> bool:
        """Whether all that CI judges off the staged lines is findings that moved: the ledger records
        their old place, and `check --write-ledger` records the new one."""
        if outside or not others:
            return False
        moves_only = {problem.kind for problem in others} <= {"ledger-moved", "ledger-stale"}
        return moves_only and not self.stale_split.other

    def may_have_caused(self, outside: list[LineKey]) -> bool:
        """Whether a row off the staged lines is new against HEAD: an unknown the attribution
        against HEAD names as new, or a finding HEAD's scan counts less of. HEAD's scan is read
        only when there is such a finding."""
        _, other_unknowns = self.unknowns_split
        if any(cause != IncompleteCause.EXTRACTOR.value for _, cause in other_unknowns):
            return True
        if not outside or self.head is None:
            return False
        head = self.head
        return any(head.lines.get(key, 0) < self.summary.lines.get(key, 0) for key in outside)

    @cached_property
    def outside_line(self) -> list[str]:
        """The one line that counts what CI judges off the staged lines, with the fix when every
        row moved, and a warning when a row is new against HEAD; empty when there is none."""
        outside = self.findings.outside
        _, others = self.problems_split
        parts = [plural(len(outside), "finding")] if outside else []
        parts += [problem_count(len(others), bool(outside))] if others else []
        if not parts:
            return []
        template = OUTSIDE
        if self.only_moves(outside, others):
            template = OUTSIDE_MOVED
        elif self.may_have_caused(outside):
            template = OUTSIDE_CAUSED
        line = template.format(
            counted=" and ".join(parts),
            them=pronoun(len(outside) + len(others)),
            ledger=self.policy.ledger,
            program=self.program,
        )
        return [line]

    def headline_line(self) -> str:
        blocking = self.findings.blocking
        owned, _ = self.problems_split
        if self.only_hoglint_failed() and not blocking:
            return COULD_NOT_JUDGE
        if blocking or owned:
            return self.verdict(blocking, owned)
        return CLEAN

    def render(self) -> str:
        """The verdict, what blocks in full, then what does not block: advisory rows, a line for
        an exception the commit adds, the debt on changed lines and the count of what CI judges."""
        blocking = self.findings.blocking
        owned, _ = self.problems_split
        out = [self.headline_line(), *self.origin_line()]
        if self.only_hoglint_failed() and not blocking:
            out.append("")
        elif blocking or owned:
            if blocking:
                out.extend(self.by_rule(blocking))
            out.extend([self.guard(blocking), ""])
        for problem in owned:
            out.extend([*self.problem_lines(problem), ""])
        explained: set[str] = set()
        for finding in blocking:
            out.extend([*self.finding_block(finding, full=finding.rule not in explained), ""])
            explained.add(finding.rule)
        out.extend(self.advisory_lines())
        notice = self.exception_notice()
        out.extend([notice] if notice is not None else [])
        out.extend(self.debt_lines())
        out.extend(self.outside_line)
        out.extend(self.notes())
        if blocking or owned:
            out.append(PAGE)
        return "\n".join(out).strip("\n") + "\n"

    # ── JSON ──

    def blocks(self, finding: FindingRecord) -> bool:
        return self.owns(finding) and finding not in self.findings.doubted

    def staged_of(self, finding: FindingRecord) -> bool | None:
        return self.owns(finding)

    @cached_property
    def judged(self) -> bool:
        """False when the run exits 3: all the commit owns is code a part of hoglint failed on,
        so nothing it owns blocks."""
        return bool(self.findings.blocking) or not self.only_hoglint_failed()

    @cached_property
    def owned_unknowns(self) -> set[int]:
        owned, _ = self.unknowns_split
        return {id(item) for item, _ in owned}

    def unknown_blocks(self, item: IncompleteRecord, cause: str) -> bool:
        return self.judged and id(item) in self.owned_unknowns

    def unknown_staged(self, item: IncompleteRecord) -> bool | None:
        return self.owns_unknown(item)

    def unattributed_outside(self) -> int:
        """The unknowns off the staged lines that no baseline labels, so no count above holds them."""
        return sum(
            1
            for item, cause in self.unknowns()
            if cause == Attribution.UNATTRIBUTED.value and not self.owns_unknown(item)
        )

    def counts(self) -> tuple[int, int, int]:
        """`CheckReport.counts`, where an unknown no baseline labels is not counted as old."""
        if self.index is None:
            advisory, old_unknowns, accepted = super().counts()
        else:
            advisory = sum(key[0] in self.summary.advisory for key in self.index.new.values())
            old_unknowns = len(self.summary.incomplete) - len(self.blocking_unknowns())
            accepted = self.index.accepted
        unattributed = sum(1 for cause in self.causes() if cause == Attribution.UNATTRIBUTED.value)
        return advisory, old_unknowns - unattributed if self.head_skipped else old_unknowns, accepted

    def json_problems(self) -> list[tuple[Problem, bool]]:
        owned, others = self.problems_split
        return [*((problem, self.judged) for problem in owned), *((problem, False) for problem in others)]

    def scope_json(self) -> dict[str, Any]:
        findings = self.findings
        owned, others = self.problems_split
        staged_counts = Counter(finding.rule for finding in findings.blocking)
        outside_counts = Counter(key[0] for key in [*findings.uncovered, *findings.outside])
        by_rule = {
            rule: {"staged": staged_counts[rule], "outside": outside_counts[rule]}
            for rule in sorted({*staged_counts, *outside_counts})
        }
        text = self.outside_line
        changes = self.changes
        out: dict[str, Any] = {
            "outside": {
                "findings": len(findings.outside),
                "problems": len(others),
                "text": text[0] if text else None,
                "unattributed_unknowns": self.unattributed_outside(),
            },
            "head_skipped": self.head_skipped,
            "blocking": {"findings": len(findings.blocking), "problems": len(owned) if self.judged else 0},
            "by_rule": by_rule,
            "staged": {
                "ledger": {"added": changes.ledger_added, "removed": len(changes.ledger_removed)},
                "exceptions": {"added": len(changes.exceptions_added), "removed": changes.exceptions_removed},
            },
        }
        if self.focus_json is not None:
            out["focus"] = dict(self.focus_json)
        return out

    def lines_json(self) -> dict[str, Any] | None:
        """What the line scope adds: the counts of what blocks and of what CI judges, the new
        findings per rule, on and off the staged lines, the debt on changed lines (each row at its
        first changed place, none cut), what the commit stages of the ledger and the exceptions
        file, and the exceptions it adds that allow a finding. `head_skipped` says the run did not
        compute HEAD's summary; `outside.unattributed_unknowns` counts the unknowns off the staged
        lines that `outside` therefore leaves out."""
        debt = []
        for path, line, finding in self.debt:
            row = self.finding_json(finding, FindingStatus.ACCEPTED.value, False)
            debt.append({**row, "path": path, "line": line, "staged": True})
        _, recorded_rows = self.debt_split
        recorded = sorted({finding.key for _, _, finding in recorded_rows})
        changes = self.changes
        return {
            **self.scope_json(),
            "debt": debt,
            "debt_advice": self.debt_advice(),
            "recorded_debt": [key_json(key) for key in recorded],
            "recorded_debt_advice": self.recorded_advice() if recorded else None,
            "allowing_exceptions": [
                {
                    "exception": entry.label(),
                    "rule": entry.rule,
                    "allows": count,
                    "widens": entry.index in changes.widened,
                }
                for entry, count in self.allowing
            ],
            "exception_notice": self.exception_notice(),
        }

    def to_json(self) -> dict[str, Any]:
        return {**super().to_json(), "format": LINE_SCOPE_FORMAT}

    def hook_json(self) -> dict[str, Any]:
        """Sort selected rows before projecting them. Discarded fields can break ties.
        Readers deduplicate by identity, so no display limit applies here."""
        rows = [self.finding_json(f, "new", True) for f in self.findings.blocking]
        rows.extend(self.finding_json(f, "advisory", False) for f in self.staged_advisories)
        unknowns = [
            self.unknown_json(item, cause, True) for item, cause in self.unknowns() if self.unknown_blocks(item, cause)
        ]
        return {
            "format": LINE_REPORT_FORMAT,
            **self.verdict_json(),
            "lines": self.scope_json(),
            "findings": [
                {k: row[k] for k in ("rule", "identity", "status", "staged", "blocking", "owners", "path", "line")}
                for row in sorted(rows, key=row_order)
            ],
            "unknowns": [
                {k: row[k] for k in ("rule", "key", "reason", "staged", "blocking", "path", "line")}
                for row in sorted(unknowns, key=row_order)
            ],
            "problems": [
                {"kind": problem.kind, "blocking": True} for problem, blocking in self.json_problems() if blocking
            ],
        }
