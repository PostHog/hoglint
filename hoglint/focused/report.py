"""The focused check's line report (docs/research/focused-design.md section 4, step 15, and section 6).

`LineReport` decides the exit code over the focused summary. The check gives it two inputs a
full check does not: HEAD's counts of a stale ledger line come from the index (`IndexHeads`), never
from a run of HEAD's tree, and a row on a staged line whose evidence names a stale index entry
that the check did not refresh is a warning, never a block (`IndexStaleReads`). This report then
differs in three ways:

- nothing off the staged lines is judged, so the outside fields of the JSON are null and the
  outside line becomes one notice;
- a dropped ledger line whose rows sit in files the check did not judge counts from the index;
- no new finding counts as moved (row 28): a commit that renames a source file and has a row that
  blocks goes to the full check (`FocusedCheck.moves_decide`). Only a stale line of a renamed
  file counts as moved, as in the full hook.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any

from hoglint.focused.index import named_paths
from hoglint.ledger.file import LineKey
from hoglint.ledger.obligations import Attribution
from hoglint.lines import LineFindings, LineReport

# `lines.focus.mode`: what the hook's check did (hoglint/focused/check.py).
QUICK = "quick"
FIRST_RUN = "first-run"
FULL = "full"
NOTICE = (
    "hoglint checked only your staged files, against a stored index{deferred}. "
    "{warned}Pre-push and CI run the full check."
)


@dataclass(frozen=True)
class IndexHeads:
    """HEAD's counts from the quick check's index (`HeadCounts`): `totals` holds HEAD's count of
    each judged ledger line, None where the index does not know it; `renamed` the lines whose rows
    sit at HEAD in a file the commit renames away."""

    totals: Mapping[LineKey, int | None]
    renamed: frozenset[LineKey]

    def count(self, key: LineKey) -> int | None:
        return self.totals.get(key)

    def moved(self, keys: frozenset[LineKey], renamed_from: set[str]) -> frozenset[LineKey]:
        return keys & self.renamed


@dataclass
class FocusInfo:
    """What the focused check did, for the JSON's `lines.focus` and the notice. `stale_modules`
    maps the module of each stale file the check did not refresh to its path; `head_totals` holds
    HEAD's count of each judged ledger line, None where the index does not know it;
    `renamed_lines` the lines whose rows sit at HEAD in a file the commit renames away."""

    index: str
    commit_files: int = 0
    dirty: int = 0
    refreshed: int = 0
    refresh_rounds: int = 0
    refresh_capped: bool = False
    stale_files: int = 0
    stale_reads: list[str] = field(default_factory=list)
    head_stale: list[str] = field(default_factory=list)
    deferred: dict[str, int] = field(default_factory=dict)
    deferred_reasons: dict[str, str] = field(default_factory=dict)
    pack_attr_gaps: list[str] = field(default_factory=list)
    focus_modules: int = 0
    edges_judged: int = 0
    stale_modules: dict[str, str] = field(default_factory=dict)
    head_totals: dict[LineKey, int | None] = field(default_factory=dict)
    stale_lines: set[LineKey] = field(default_factory=set)
    renamed_lines: set[LineKey] = field(default_factory=set)
    # What became of the index after the verdict (`FocusedCheck.patch`), empty when the check had
    # nothing to write: a patch that gives up or fails is otherwise silent, and the next check
    # pays for it.
    patch: str = ""

    def json(self, warnings: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "mode": QUICK,
            "reason": "",
            "index": self.index,
            "patch": self.patch,
            "commit_files": self.commit_files,
            "dirty": self.dirty,
            "refreshed": self.refreshed,
            "refresh_rounds": self.refresh_rounds,
            "refresh_capped": self.refresh_capped,
            "stale_files": self.stale_files,
            "stale_reads": sorted(self.stale_reads),
            "head_stale_files": sorted(self.head_stale),
            "warnings": warnings,
            "deferred": dict(sorted(self.deferred.items())),
            "deferred_reasons": dict(sorted(self.deferred_reasons.items())),
            "pack_attr_gaps": self.pack_attr_gaps,
            "focus_modules": self.focus_modules,
            "edges_judged": self.edges_judged,
        }


@dataclass(frozen=True)
class IndexStaleReads:
    """The stale index entries a row may have read, by name (`StaleReads`): the module of each
    stale file the check did not refresh (module -> path), and the ledger lines whose count comes
    partly from a stale file."""

    modules: Mapping[str, str]
    lines: frozenset[LineKey]

    def paths(self, names: Iterable[str]) -> list[str]:
        return sorted(named_paths(names, self.modules))

    def line(self, key: LineKey) -> bool:
        return key in self.lines


class FocusedLineReport(LineReport):
    def __init__(self, *args: Any, focus: FocusInfo, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.focus = focus

    # ── scope ──

    @cached_property
    def findings(self) -> LineFindings:  # type: ignore[override]
        found = LineReport.findings.func(self)
        # A dropped ledger line whose rows sit in files the check did not judge has no fresh row;
        # the index's count still tells that the staged code has more than the staged ledger
        # (row 23). The findings that warn count as owned here: their rows are fresh.
        owned_rows = [*found.blocking, *found.doubted]
        uncovered = list(found.uncovered)
        for key, (_, after) in sorted(self.changes.dropped.items()):
            owned = sum(1 for finding in owned_rows if finding.key == key)
            missing = self.summary.lines.get(key, 0) - after - owned - uncovered.count(key)
            uncovered.extend([key] * max(0, missing))
        return LineFindings(found.blocking, uncovered, [], found.doubted)

    def owns_unattributed(self) -> bool:
        """Whether an unknown on a staged line sits in a file whose HEAD blob the index never
        judged: it has no HEAD reference to attribute it against."""
        head_stale = set(self.focus.head_stale)
        return any(
            cause == Attribution.UNATTRIBUTED.value and item.path in head_stale and self.owns_unknown(item)
            for item, cause in self.unknowns()
        )

    # ── words ──

    @cached_property
    def outside_line(self) -> list[str]:  # type: ignore[override]
        # Read the parts that add warnings first, so the notice counts them.
        _ = self.findings, self.unknowns_split, self.stale_split
        deferred = f" ({len(self.focus.deferred)} rules deferred)" if self.focus.deferred else ""
        warned = f"{len(self.doubts)} rows read older index entries and do not block. " if self.doubts else ""
        return [NOTICE.format(deferred=deferred, warned=warned)]

    # ── JSON ──

    def scope_json(self) -> dict[str, Any]:
        out = LineReport.scope_json(self)
        out["outside"] = {"findings": None, "problems": None, "text": None, "unattributed_unknowns": None}
        out["by_rule"] = {rule: {**counts, "outside": None} for rule, counts in out["by_rule"].items()}
        out["focused"] = True
        out["focus"] = self.focus.json(self.doubts)
        return out

    def hook_json(self) -> dict[str, Any]:
        return {**LineReport.hook_json(self), "focused": True}

    def to_json(self) -> dict[str, Any]:
        return {**LineReport.to_json(self), "focused": True}
