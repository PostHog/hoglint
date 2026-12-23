"""The focused judgment (docs/research/focused-design.md section 4, steps 8 to 14).

`Engine` runs it with an `EngineScope`: the evaluator labels only the modules the commit's edges
read and judges only the commit's edges (`ScopedRuleContext`, section 9 of the design). The ledger
is counted from the fresh rows plus the index's per-file counts of every other file
(`IndexCounts`). Rules the index cannot serve yet run nothing: `FocusPlan` names them and why, and
the check counts them.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hoglint.config.model import Config, RuleSpec
from hoglint.config.schema import CORE_EDGE_ATTRIBUTES, CORE_EDGE_KINDS
from hoglint.focused.index import FileResults, FocusedIndex, IndexKey, line_key, line_text
from hoglint.ledger.envelope import Envelope
from hoglint.ledger.file import LedgerFile, LineKey
from hoglint.ledger.growth import DST_SYMBOL, SRC_MODULE
from hoglint.ledger.records import ExceptionsRecord, IncompleteRecord, Portable, StoredFindings
from hoglint.ledger.scan import GrowthColumns, ScanSummary, fill_from_result, finding_rows, source_labels
from hoglint.model import SCHEMA_VERSION
from hoglint.rules.base import rule_kinds
from hoglint.rules.engine import RunResult, counted_lines
from hoglint.rules.exceptions import ExceptionsFile
from hoglint.selectors import Bare, Compare, Literal, Ref, selector_operands
from hoglint.source import active_packs

# The edge fields only a pack sets, on an edge it makes or refines (`Refinement`): how the edge is
# used. Core's own word for a use is `edge.use`.
SHAPE_FIELDS = frozenset({"shape", "shape_detail"})
# The primitives the focused evaluator judges per edge (judge mode).
SERVED_PRIMITIVES = frozenset({"edge", "entrypoint", "signature"})


class PackVocabulary:
    """What only the active packs give an edge, so core names none of it (principle 4): the
    config's vocabulary minus core's, and the packs' own declarations. A focused link runs no
    pack, so none of it is there.

    `kinds`: the edge kinds only a pack makes. `refinements`: the attributes a pack sets only on
    core edges of the kinds it refines (`refined_attributes`); without the pack those edges read
    them as absent. `selecting`: the fields a rule cannot select by on a focused link, the use
    shape and every other pack attribute, which only the pack's own edges and uses carry."""

    def __init__(self, config: Config) -> None:
        packs = [pack for pack, _ in active_packs(config)]
        made = {kind for pack in packs for kind in pack.edge_kinds}
        self.kinds = frozenset((set(config.edge_kinds) | made) - set(CORE_EDGE_KINDS))
        self.refinements = frozenset(name for pack in packs for name in getattr(pack, "refined_attributes", ()))
        attributes = set(config.edge_attributes) - set(CORE_EDGE_ATTRIBUTES)
        self.selecting = frozenset(SHAPE_FIELDS | (attributes - self.refinements))


def edge_reads(spec: RuleSpec, fields: frozenset[str]) -> list[Compare | Bare]:
    """The selector leaves of `spec` that read one of the edge `fields`."""
    return [
        leaf
        for leaf, operands in selector_operands(spec)
        if any(
            isinstance(o, Ref) and len(o.path) == 2 and o.path[0] == "edge" and o.path[1] in fields for o in operands
        )
    ]


def excludes_only(leaf: Compare | Bare) -> bool:
    """`edge.<shape> != '<text>'`: true where the edge has no shape, as on a focused link."""
    return (
        isinstance(leaf, Compare)
        and leaf.op == "!="
        and isinstance(leaf.right, Literal)
        and isinstance(leaf.right.value, str)
    )


class FocusPlan:
    """Per rule, served (empty reason) or deferred with why (design section 5). `gaps` names the
    served rules that read refinement attrs a pack sets, in a selector or an identity column: they
    read them as absent on the edges the pack refines, so a row that blocks may be none, and a
    ledger line may count too low (`gap_blocks`, `pack_made_stale`). `pack_read` names those and the
    served rules that also read edges only a pack makes: the quick link's counts of their ledger
    lines may be wrong."""

    def __init__(self, config: Config) -> None:
        self.vocabulary = PackVocabulary(config)
        self.reasons = {spec.id: self.reason(spec) for spec in config.rules.values()}
        self.gaps = sorted(
            spec.id for spec in config.rules.values() if not self.reasons[spec.id] and self.reads_refinements(spec)
        )
        self.pack_read = frozenset(
            spec.id
            for spec in config.rules.values()
            if not self.reasons[spec.id]
            and (spec.id in self.gaps or self.reads_pack_kinds(rule_kinds(spec, config.views)))
        )

    def reads_refinements(self, spec: RuleSpec) -> bool:
        names = self.vocabulary.refinements
        return bool(edge_reads(spec, names)) or any(f"edge.{name}" in spec.identity for name in names)

    def reads_pack_kinds(self, kinds: tuple[str, ...]) -> bool:
        """A rule with no kinds of its own and none from its view reads every kind."""
        return not kinds or not self.vocabulary.kinds.isdisjoint(kinds)

    def reason(self, spec: RuleSpec) -> str:
        if spec.primitive not in SERVED_PRIMITIVES:
            return f"primitive {spec.primitive}"
        if spec.classify:
            # An inventory compares its classification file with every identity the run sees.
            return "inventory"
        if spec.allow_shapes or spec.deny_shapes:
            return "pack shapes"
        if spec.kinds and set(spec.kinds) <= self.vocabulary.kinds:
            return "pack kinds"
        # A rule that only excludes a field (`edge.shape != 'registered'`) is true where the edge
        # has none, as on a focused link, so it is served.
        if not all(excludes_only(leaf) for leaf in edge_reads(spec, self.vocabulary.selecting)):
            return "pack shapes"
        return ""

    def served(self, spec: RuleSpec) -> bool:
        return not self.reasons.get(spec.id, "")

    def deferred(self) -> dict[str, str]:
        return {rule: reason for rule, reason in self.reasons.items() if reason}


@dataclass
class IndexCounts:
    """The ledger lines a focused check judges, and their counts in every file outside the
    commit, from the index (section 4, step 12). `base` holds the lines the index counts in the
    commit's files; `stale` the stale files, so a line whose count comes partly from one is known.
    A deferred rule's lines are not judged: its rows in the commit's files were not made again, so
    a sum would read them as gone."""

    index: FocusedIndex
    key: IndexKey
    commit: frozenset[str]
    stale: frozenset[str]
    base: set[str] = field(default_factory=set)
    deferred: frozenset[str] = frozenset()
    lines: set[LineKey] = field(default_factory=set)
    stale_lines: set[LineKey] = field(default_factory=set)
    # Per stale line, the stale files that hold its rows.
    stale_paths: dict[LineKey, set[str]] = field(default_factory=dict)
    # Per judged line, the counted rows the index holds in every file outside the commit.
    others: dict[LineKey, int] = field(default_factory=dict)
    # Per line, HEAD's counted rows in the judged files outside the commit that the index holds
    # at HEAD's blob: the offer readers.
    heads: dict[LineKey, int] = field(default_factory=dict)
    # Lines of deferred rules the check judges anyway, with their staged and HEAD counts: the
    # cycle pairs a commit breaks.
    served: dict[LineKey, int] = field(default_factory=dict)
    served_head: dict[LineKey, int] = field(default_factory=dict)
    # The served rules whose stored counts can be too high (`with_pack_counts`).
    pack_read: frozenset[str] = frozenset()
    # The cycle rules' stale lines the check judges (hoglint/focused/relations.py `PackageCycles`).
    cycles: Any = None

    def count(self, result: RunResult, ctx: Any) -> dict[LineKey, int]:
        """The judged lines' counts after the rules ran (`ScopeLines`): the cycle pairs first,
        since they read the run's labels, then the fresh rows plus the index's other files."""
        if self.cycles is not None:
            self.cycles.judge(ctx)
            self.served = dict(self.cycles.served)
            self.served_head = dict(self.cycles.head_counts)
        return self.scan(counted_lines(result, result.config), result.config)

    def scan(self, fresh: Mapping[LineKey, int], config: Config) -> dict[LineKey, int]:
        wanted = {line_text(key) for key in fresh} | self.base
        stored = self.index.counts(self.key, wanted)
        out: dict[LineKey, int] = {}
        for text in sorted(wanted):
            key = line_key(text)
            if key[0] in self.deferred:
                continue
            others = {path: n for path, n in stored.get(text, {}).items() if path not in self.commit}
            stale = {path for path in others if path in self.stale}
            if stale:
                self.stale_lines.add(key)
                self.stale_paths[key] = stale
            self.others[key] = sum(others.values())
            total = fresh.get(key, 0) + self.others[key]
            spec = config.rules.get(key[0])
            if spec is not None and not spec.counted:
                total = min(total, 1)
            self.lines.add(key)
            if total:
                out[key] = total
        for key, n in sorted(self.served.items()):
            self.lines.add(key)
            if n:
                out[key] = n
        return out

    def restricted(self, ledger: LedgerFile) -> LedgerFile:
        """The ledger with only the lines this check judges."""
        return dataclasses.replace(ledger, lines={key: n for key, n in ledger.lines.items() if key in self.lines})


def file_results(
    result: RunResult,
    modules: Mapping[str, str],
    blobs: Mapping[str, str],
    incomplete: Iterable[IncompleteRecord],
    core_count: int,
    paths: Iterable[str] | None = None,
) -> dict[str, FileResults]:
    """Per file, what one judgment gave (the index's `files` rows): a row belongs to the file of
    its source module, an unknown to its path, else to its subject's file. `core_count` is the
    link's count of core edges: the edges after them are the packs'."""
    wanted = None if paths is None else set(paths)
    out: dict[str, FileResults] = {}

    def at(path: str) -> FileResults | None:
        if wanted is not None and path not in wanted:
            return None
        if path not in out:
            out[path] = FileResults(blobs.get(path, ""))
        return out[path]

    for rule_id, run in result.runs.items():
        table = run.findings
        for row in range(len(table)):
            subjects = table.subjects(row)
            path = modules.get(subjects[0], "") if subjects else ""
            found = at(path) if path else None
            if found is None:
                continue
            found.rows[rule_id] = found.rows.get(rule_id, 0) + 1
            if table.counts(row):
                line = line_text((rule_id, table.identity(row)))
                found.counts[line] = found.counts.get(line, 0) + 1
                if line not in found.pack_lines and any(edge >= core_count for edge in table.row_witness_ids(row)):
                    found.pack_lines.append(line)
    for item in incomplete:
        path = item.path or (modules.get(item.subjects[0], "") if item.subjects else "")
        found = at(path) if path else None
        if found is not None:
            found.obligations.append([item.rule, item.key, item.reason, item.mark])
    if wanted is not None:
        for path in wanted:
            if path in blobs:
                at(path)
    return out


def at_head(
    path: str, versions: list[FileResults], heads: Mapping[str, str], index_blobs: Mapping[str, str]
) -> FileResults | None:
    """The index's results of `path` at HEAD's blob. A file the first run judged with no row has
    no stored results: the blob map tells that the index judged HEAD's blob. None when the index
    never judged HEAD's blob of the file (head-stale), or HEAD lacks the file."""
    head = heads.get(path)
    if head is None:
        return None
    found = next((version for version in versions if version.blob == head), None)
    if found is None and index_blobs.get(path) == head:
        return FileResults(head)
    return found


def head_reference(
    results: Mapping[str, list[FileResults]], heads: Mapping[str, str], index_blobs: Mapping[str, str]
) -> dict[Any, list[str]]:
    """HEAD's obligations for the commit's files, from the index. A file HEAD lacks is new, and
    one whose HEAD blob the index never judged (head-stale, `head_results`) has none known."""
    reference: dict[Any, list[str]] = {}
    for path, versions in results.items():
        if path not in heads:
            continue
        found = at_head(path, versions, heads, index_blobs)
        if found is None:
            continue
        for rule, key, reason, mark in found.obligations:
            reference.setdefault((rule, key, reason), []).append(mark)
    return {obligation: sorted(marks) for obligation, marks in reference.items()}


def head_lines(
    results: Mapping[str, list[FileResults]], heads: Mapping[str, str], index_blobs: Mapping[str, str]
) -> dict[LineKey, int]:
    """HEAD's counts of the ledger lines whose rows sit in the commit's files, where the index
    judged HEAD's blob of the file (row 22, local part)."""
    out: dict[LineKey, int] = {}
    for path, versions in results.items():
        found = at_head(path, versions, heads, index_blobs)
        if found is None:
            continue
        for text, n in found.counts.items():
            key = line_key(text)
            out[key] = out.get(key, 0) + n
    return out


def renamed_lines(
    results: Mapping[str, list[FileResults]],
    heads: Mapping[str, str],
    index_blobs: Mapping[str, str],
    renamed_from: Iterable[str],
) -> set[LineKey]:
    """The ledger lines whose rows sit, at HEAD, in a file the commit renames away. The full hook
    reads the same set from HEAD's witness paths (`LineReport.stale_split`): every counted identity
    holds `src.module`, so a line's rows and witnesses sit in its source module's file."""
    out: set[LineKey] = set()
    for path in renamed_from:
        found = at_head(path, results.get(path, []), heads, index_blobs)
        if found is not None:
            out.update(line_key(text) for text in found.counts)
    return out


def payers(
    keys: Iterable[LineKey],
    ledger: LedgerFile,
    growth: Mapping[str, GrowthColumns | None],
    identities: Mapping[str, tuple[str, ...]],
) -> set[LineKey]:
    """The lines of `ledger` whose over-record could pay for the growth of `keys` in the full
    hook's growth check (`AttributionCheck`). A growth key is the identity columns it names plus
    labels of the line's source module, so the lines of the same rule with the same identity
    columns hold every line of the key; ignoring the labels, which only the full scan knows for
    every module, keeps a superset. A rule with no growth columns (None) keys growth by the whole
    identity. Retarget admission pays with a line of the same source module and another target,
    for a rule whose identity holds both."""
    out: set[LineKey] = set()
    for rule, identity in keys:
        columns = growth.get(rule)
        positions = range(len(identity)) if columns is None else [c for c in columns if isinstance(c, int)]
        names = identities.get(rule, ())
        retarget = DST_SYMBOL in names and SRC_MODULE in names and len(names) == len(identity)
        for line in ledger.lines:
            if line[0] != rule or line == (rule, identity) or len(line[1]) != len(identity):
                continue
            same_growth = all(line[1][at] == identity[at] for at in positions)
            same_source = retarget and all(
                line[1][at] == identity[at] for at, name in enumerate(names) if name != DST_SYMBOL
            )
            if same_growth or same_source:
                out.add(line)
    return out


def focused_summary(
    result: RunResult,
    config: Config,
    modules: Mapping[str, str],
    labelled: Iterable[str],
    envelope: Envelope,
    roots: tuple[Path, ...],
    exceptions: ExceptionsFile | None,
    ledger: LedgerFile | None,
) -> ScanSummary:
    """The parts of `ScanSummary.from_run` a line report reads (section 4, step 13). Labels are
    read only for modules the focused evaluator labelled; stale exceptions are row 26, deferred."""
    portable = Portable.of(*roots)
    summary = ScanSummary(envelope=envelope, schema=SCHEMA_VERSION, lines=dict(result.scan))
    fill_from_result(summary, result, config, portable, ledger)
    summary.findings = StoredFindings(finding_rows(result, portable, None, None))
    summary.labels = source_labels(result, summary.growth, summary.findings, set(labelled))
    summary.exceptions = dataclasses.replace(ExceptionsRecord.of(result.exceptions, exceptions), stale=())
    summary.modules = dict(modules)
    return summary


def merged(new: FileResults, old: FileResults | None, deferred: set[str]) -> FileResults:
    """A judged file's new results, with the old ones of every deferred rule kept: a rule the
    focused check did not run must not lose the index's rows of the file (its counts still feed
    other checks' sums). The old `pack_lines` stay too: the focused link holds no pack edge, so
    only a first run knows them."""
    if old is None:
        return new
    out = dataclasses.replace(
        new,
        rows=dict(new.rows),
        counts=dict(new.counts),
        obligations=list(new.obligations),
        pack_lines=list(old.pack_lines),
    )
    for rule, n in old.rows.items():
        if rule in deferred:
            out.rows[rule] = n
    for text, n in old.counts.items():
        if line_key(text)[0] in deferred:
            out.counts[text] = n
    out.obligations.extend(item for item in old.obligations if item[0] in deferred)
    return out


def with_pack_counts(new: FileResults, old: FileResults | None, plan: FocusPlan, config: Config) -> FileResults:
    """The new results of a file outside the commit, with the higher of its old and new count for each
    ledger line of a rule that reads what only a pack gives (`FocusPlan.pack_read`). The focused link
    holds no such edge or attribute, so the new results can lack a line that one of them counts, and
    the next checks would read a line the file still has as stale.

    The kept count is too high when the edge did go. The full check still judges each stale or
    dropped line of these rules (`pack_made_stale`), and each block such a line could pay for
    (`FocusedCheck.over_recorded`), and a check that judges the file as its own writes the count
    anew. A line whose identity lacks `src.module` is not kept: other files count it too, so a
    count too high here would hide that the commit took the last finding of it."""
    if old is None:
        return new
    for text, n in old.counts.items():
        rule = line_key(text)[0]
        if rule in plan.pack_read and SRC_MODULE in config.rules[rule].identity:
            new.counts[text] = max(n, new.counts.get(text, 0))
    return new


def split_obligations(
    incomplete: Iterable[IncompleteRecord], modules: Mapping[str, str], head_stale: set[str]
) -> tuple[dict[Any, list[str]], dict[Any, list[str]]]:
    """The run's obligations, split: those of files whose HEAD version the index judged, and
    those of head-stale files, which no reference can label (`UNATTRIBUTED`): one the commit owns
    sends it to the full check (`FocusedLineReport.owns_unattributed`)."""
    known: dict[Any, list[str]] = {}
    unknown: dict[Any, list[str]] = {}
    for item in incomplete:
        path = item.path or (modules.get(item.subjects[0], "") if item.subjects else "")
        side = unknown if path in head_stale else known
        side.setdefault((item.rule, item.key, item.reason), []).append(item.mark)
    return (
        {obligation: sorted(marks) for obligation, marks in known.items()},
        {obligation: sorted(marks) for obligation, marks in unknown.items()},
    )
