"""A run summary: what one (code, policy, engine) run produced, in the form compare, check and
query read. It is hoglint's one cached artifact (see `store.py`).

`hoglint scan` writes it as zstd-compressed JSON, so a base engine can run in its own checkout
and process. The file carries a protocol version and its envelope (see `envelope.py`); a reader
refuses any other protocol instead of guessing. It holds:
- lines and growth: the scan's ledger line counts, level lines included, and each ledgered
  rule's growth-key columns; a column the identity does not hold is a label of the line's source
  module, and `labels` keeps that label, and the group field's, of every source module a line or a
  finding names;
- findings: every finding with its identity, status, witnesses, owner module and subjects,
  allowed ones included (owners themselves are read at render time), and the message and site
  of each finding `check` prints;
- incomplete: every incomplete item in run order with its cause and a line-free fingerprint, so
  the count and a replacement under one key both survive serialization;
- triples: (src group, dst group, edge kind, context), when `with_triples` says they were listed;
- couplings and witnesses: what move admission reads, cut to `scope`, the modules a rename touches;
- levels: the groups that pass each level, and why the others fail (a blocking finding by its
  key, not its message); the groups that claim a level, with the reasons of each one that fails
  it, and why a level's claims cannot be read;
- what else `check` prints: ledger equality, stale exceptions with every review date, exception
  problems, advisory rules, and the module of each path for `--changed`;
- ledger: the `source` of the ledger file the run read, so a summary stands in for a `check` run
  only when that run would read the same ledger (see `RunMemo` in cli.py);
- removals: what the removal records and clean packages read (see `removals.py`); None in a
  summary of protocol 6 or 7, which had none;
- offered: the rules with `offered = true`, whose growth an export the change adds can explain
  (`growth.py`, export admission).

A reader reads protocols 6 and 7 too: an older pinned base engine writes them, and the change
that pins a newer engine must not fail for that alone. Their lock rows (protocol 7) are not read.

A summary holds no absolute path and nothing that depends on the day or the machine, so one
built on Linux CI serves a Mac.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from hashlib import sha256
from itertools import repeat
from pathlib import Path
from typing import Any

import orjson
from compression import zstd

from hoglint.config.model import Config, RuleSpec
from hoglint.config.schema import canonical
from hoglint.constants import context_sets
from hoglint.core.work import count as work_count
from hoglint.ledger.cache import write_atomic
from hoglint.ledger.couplings import Coupling, CouplingScan
from hoglint.ledger.envelope import PROTOCOL, Envelope, short_digest
from hoglint.ledger.equality import EqualityResult, LineDiff
from hoglint.ledger.file import LedgerFile, LineKey, is_level_line, parse_key, render_key
from hoglint.ledger.records import (
    BlockRecord,
    ExceptionsRecord,
    FindingIndex,
    IncompleteRecord,
    Portable,
    ShownRecord,
    StoredFindings,
    equality_from_json,
    equality_to_json,
    touches,
)
from hoglint.ledger.removals import RemovalScan, removal_scan
from hoglint.model import SCHEMA_VERSION, Context, Edge, FindingStatus, Graph, IncompleteCause, LimitSite, WitnessRow
from hoglint.native.graph import NativeGraph, NativeSymbols
from hoglint.project_python import ProjectPython
from hoglint.rules.engine import UNREADABLE, RunResult
from hoglint.rules.exceptions import ExceptionsFile
from hoglint.rules.findings import FindingTable
from hoglint.rules.rule_store import RuleImage

ZSTD_LEVEL = 1  # a whole-repo summary shrinks about 20 times at level 1, in a few hundredths of a second
# The parts a reader loads on their own (see store.py), and the fields each part holds.
SUMMARY_SECTIONS: dict[str, tuple[str, ...]] = {
    "envelope": (
        "protocol",
        "envelope",
        "builtins",
        "schema",
        "growth",
        "docs",
        "scope",
        "with_triples",
        "advisory",
        "offered",
        "ledger",
    ),
    "incompletes": ("incomplete", "advisory_incomplete", "poison_origins"),
    "findings": ("findings", "lines", "labels", "equality", "exceptions", "modules"),
    "couplings": ("triples", "couplings", "witnesses"),
    "levels": ("levels", "level_failures", "level_claims", "claim_errors", "limits"),
    "removals": ("removals",),
}
ALL_SECTIONS = frozenset(SUMMARY_SECTIONS)
Triple = tuple[str, str, str, str]  # (src group, dst group, edge kind, context)
# A rule's growth-key columns: an identity index, or (field, index) for that field's label of the
# module at an identity index.
GrowthColumns = tuple[int | tuple[str, int], ...]
ModuleLabels = dict[str, dict[str, str]]  # field -> source module -> its label ("" when none)
# The protocols a reader reads: its own, and the two before, whose summaries hold no removals.
READABLE_PROTOCOLS = frozenset({PROTOCOL, 7, 6})
SOURCE_MODULE = "src.module"
Obligation = tuple[str, str, str]  # (rule, key, reason)


class ProtocolError(Exception):
    """A summary file this engine cannot read."""


def is_shown(
    status: FindingStatus, witnesses: tuple[WitnessRow, ...], subjects: tuple[str, ...], touched: set[str] | None
) -> bool:
    """Whether `check` prints a finding: a new one, and with `--changed` (`touched` holds the
    changed paths and modules) also accepted debt whose witness or subject is touched."""
    if status is FindingStatus.NEW:
        return True
    if touched is None or status is not FindingStatus.ACCEPTED:
        return False
    return touches(touched, (witness[StoredFindings.WITNESS_PATH] for witness in witnesses), subjects)


def shown_column(
    table: FindingTable,
    statuses: list[FindingStatus],
    witnesses: list[tuple[WitnessRow, ...]],
    subjects: list[tuple[str, ...]],
    portable: Portable,
    touched: set[str] | None,
) -> list[Any]:
    """The stored message and site of each row `check` prints (`is_shown`), None for any
    other. With no `touched` set `check` prints only new rows, so only they are asked."""
    shown: list[Any] = [None] * len(statuses)
    if touched is None:
        asked: Iterable[int] = [row for row, status in enumerate(statuses) if status is FindingStatus.NEW]
    else:
        asked = range(len(statuses))
    for row in asked:
        if is_shown(statuses[row], witnesses[row], subjects[row], touched):
            shown[row] = ShownRecord.of(table.finding(row), portable).to_json()
    return shown


def messages(image: RuleImage, table: FindingTable, statuses: list[FindingStatus], portable: Portable) -> list[Any]:
    """The actual wording inputs, independent of row position, select
    a message. The same identity can have several different sites."""
    before = image.page(0)
    old = dict(orjson.loads(before)) if before else {}
    current: dict[str, list[Any]] = {}
    shown: list[Any] = [None] * len(statuses)
    rendered = 0
    for i, status in enumerate(statuses):
        if status is not FindingStatus.NEW:
            continue
        source, at = table.source_of[i], table.source_at[i]
        if source:
            words = table.taken[source][0].presentation(at)
        else:
            # Eager findings already carry a message. The lazy edge
            # handle on an export or inventory row supplies only its site.
            finding = table.objects.objects[at]
            detail: Any = finding.detail
            if hasattr(detail, "handle"):
                words = orjson.dumps((detail.message, detail.handle.row()[1:3]))
            else:
                ready = detail.get()
                words = orjson.dumps((ready.message, (ready.site.path, ready.site.line) if ready.site else None))
        digest = sha256(orjson.dumps((source, table.identity(i))))
        digest.update(words)
        key = digest.hexdigest()
        value: list[Any] | None = old.get(key)
        if value is None:
            found = table.finding(i)
            site = found.site
            value = [found.message, site.path if site else "", site.line if site else 0]
            rendered += 1
        current[key] = value
        shown[i] = [portable.text(value[0]), value[1], value[2]]
    if old != current:
        image.save_from([(0, orjson.dumps(list(current.items())))])
    work_count("summary_rendered", rendered)
    return shown


def raw_chunk(image: RuleImage, table: FindingTable, rows: list[Any]) -> bytes:
    # The ordered witness stamp covers local positions, repetitions
    # and object witnesses. Include every other serialized column.
    stamp = sha256(table.witness_stamp)
    stamp.update(orjson.dumps([(*row[:4], *row[5:]) for row in rows]))
    key = stamp.digest()
    data = image.page(1)
    if data and data[:32] == key:
        work_count("summary_raw_hits", len(rows))
        chunk = data[32:]
    else:
        chunk = orjson.dumps(rows)[1:-1]
        image.save_from([(1, key + chunk)])
    if image.verify and chunk != orjson.dumps(rows)[1:-1]:
        raise AssertionError("incorrect ordered finding chunk")
    return chunk


def finding_rows(
    result: RunResult, portable: Portable, touched: set[str] | None, index: FindingIndex | None = None
) -> list[Any]:
    """Every finding of a run as the findings section stores it (`FindingRecord.to_json`), built
    from each rule's table: a Finding is made only for a row `check` prints, for its message."""
    out: list[Any] = []
    for rule, run in result.runs.items():
        table = run.findings
        statuses = table.statuses()
        witnesses, owners, subjects = table.stored_parts()
        columns: list[Iterable[Any]] = [()] * StoredFindings.FIELDS
        columns[StoredFindings.RULE] = repeat(rule)
        identities = [table.identities[place] for place in table.identity_at]
        columns[StoredFindings.IDENTITY] = identities
        columns[StoredFindings.STATUS] = [status.value for status in statuses]
        image = RuleImage(rule.encode(), [-32], result.images)
        if index is None:
            shown = shown_column(table, statuses, witnesses, subjects, portable, touched)
            work_count("summary_rendered", sum(1 for entry in shown if entry is not None))
        else:
            shown = messages(image, table, statuses, portable)
            if image.verify and shown != shown_column(table, statuses, witnesses, subjects, portable, touched):
                raise AssertionError("incorrect saved messages")
        columns[StoredFindings.SHOWN] = shown
        if index is not None:
            index.bind(
                RuleImage(rule.encode(), [-22], result.images),
                table.witness_stamp,
                len(out),
                rule,
                identities,
                statuses,
                witnesses,
                shown,
                subjects,
            )
        columns[StoredFindings.WITNESSES] = witnesses
        columns[StoredFindings.OWNER] = owners
        columns[StoredFindings.SUBJECTS] = subjects
        columns[StoredFindings.LEDGERABLE] = map(bool, table.ledgerable)
        columns[StoredFindings.UNKNOWN] = map(bool, table.unknown)
        rows = list(zip(*columns, strict=False))
        if index is not None and rows:
            index.chunks.append(raw_chunk(image, table, rows))
        out.extend(rows)
    return out


def fingerprint(edge: Edge | None) -> str:
    """What tells apart two items of one obligation without line numbers: the site's scope and the
    edge's use, shape and attributes. Empty for an item that no single edge raised."""
    if edge is None:
        return ""
    attrs = canonical(sorted(edge.attrs))
    return short_digest([edge.site.scope, edge.kind, edge.surface, edge.use, edge.shape, edge.shape_detail, attrs])


def growth_columns(identity: tuple[str, ...], growth_key: tuple[str, ...]) -> GrowthColumns:
    """A growth key as columns: an identity column by its index, any other `src.<field>` as that
    field's label of the module the identity's `src.module` names (the schema allows no other)."""
    return tuple(
        identity.index(column) if column in identity else (column.removeprefix("src."), identity.index(SOURCE_MODULE))
        for column in growth_key
    )


def source_columns(rules: Iterable[RuleSpec]) -> dict[str, int]:
    """Per rule whose identity names a source module, the index of that column."""
    return {rule.id: rule.identity.index(SOURCE_MODULE) for rule in rules if SOURCE_MODULE in rule.identity}


def source_labels(
    result: RunResult, growth: dict[str, GrowthColumns], findings: StoredFindings, labelled: set[str] | None = None
) -> ModuleLabels:
    """The labels a growth key reads of a line's source module: each derived field's, and the group
    field's, so a policy that starts to derive the group judges the base scan by the same key.
    Every source module a ledgered line names gets them, and the source module of every finding,
    which `query --by` reads. A run that labelled only some modules (a scoped `Engine`) gives
    them as `labelled`: the others' labels were never asked."""
    names = {column[0] for columns in growth.values() for column in columns if not isinstance(column, int)}
    if result.config.roles.group:
        names.add(result.config.roles.group)
    columns = source_columns(result.config.rules.values())
    modules: set[str] = set()
    for rule, identity in result.scan:
        if rule in columns:
            modules.add(identity[columns[rule]])
    modules.update(findings.source_module(row, columns) for row in findings.rows)
    modules.discard("")
    if labelled is not None:
        modules &= labelled
    labeler = result.labeler
    return {
        name: {module: labeler.known_text(module, name) or "" for module in sorted(modules)} for name in sorted(names)
    }


def fill_from_result(
    summary: ScanSummary, result: RunResult, config: Config, portable: Portable, ledger: LedgerFile | None
) -> None:
    """The parts of a summary that every summary of a judged run takes from the run alike: a full
    check's (`ScanSummary.from_run`) and a quick check's (hoglint/focused/evaluate.py), so a part
    added here reaches both."""
    summary.ledger = ledger.source if ledger is not None else ""
    for rule in config.rules.values():
        if rule.ledger and rule.identity:
            summary.growth[rule.id] = growth_columns(rule.identity, rule.growth_key)
    summary.docs = {rule.id: rule.doc for rule in config.rules.values() if rule.doc}
    summary.incomplete = [IncompleteRecord.of(item, fingerprint(item.edge), portable) for item in result.incomplete()]
    summary.advisory_incomplete = [
        IncompleteRecord.of(item, fingerprint(item.edge), portable) for item in result.advisory_incomplete()
    ]
    summary.limits = list(result.limits)
    summary.poison_origins = list(result.poison_origins)
    summary.equality = result.equality
    summary.advisory = frozenset(rule for rule in config.rules if result.advisory(rule))
    summary.offered = frozenset(rule.id for rule in config.rules.values() if rule.offered)


@dataclass(frozen=False, slots=True)
class ScanSummary:
    envelope: Envelope = field(default_factory=Envelope)
    # The project's Python's builtin names the run read (`ProjectPython.builtins_digest`); the
    # store reads a summary of other names as a miss. Empty in a summary of an older engine.
    builtins: str = ""
    schema: int = 0
    lines: dict[LineKey, int] = field(default_factory=dict)
    growth: dict[str, GrowthColumns] = field(default_factory=dict)
    labels: ModuleLabels = field(default_factory=dict)
    docs: dict[str, str] = field(default_factory=dict)  # rule -> its doc, for what `check` prints
    findings: StoredFindings = field(default_factory=StoredFindings)
    incomplete: list[IncompleteRecord] = field(default_factory=list)
    # the unknowns of advisory rules: shown, never blocking, never attributed
    advisory_incomplete: list[IncompleteRecord] = field(default_factory=list)
    # The lines that leave the names of every module unread, as (path, line): what the unknowns can
    # come from. No obligation holds one, so a line that moves makes no unknown new. Empty in a
    # summary of an older engine.
    poison_origins: list[tuple[str, int]] = field(default_factory=list)
    triples: set[Triple] = field(default_factory=set)
    with_triples: bool = False
    scope: frozenset[str] = frozenset()
    couplings: dict[Coupling, int] = field(default_factory=dict)
    witnesses: dict[LineKey, list[Coupling]] = field(default_factory=dict)
    levels: dict[str, list[str]] = field(default_factory=dict)
    level_failures: dict[str, dict[str, list[BlockRecord]]] = field(default_factory=dict)
    # level -> group -> (the file that claims the level, why the group fails it; empty when it passes)
    level_claims: dict[str, dict[str, tuple[str, list[str]]]] = field(default_factory=dict)
    claim_errors: dict[str, str] = field(default_factory=dict)  # level -> why its claims cannot be read
    limits: list[LimitSite] = field(default_factory=list)  # where a written limit of the reading applies
    equality: EqualityResult | None = None
    exceptions: ExceptionsRecord = field(default_factory=ExceptionsRecord)
    advisory: frozenset[str] = frozenset()
    offered: frozenset[str] = frozenset()  # the rules with `offered = true`
    modules: dict[str, str] = field(default_factory=dict)
    ledger: str = ""  # the run ledger's `source`; empty when unknown
    removals: RemovalScan | None = None  # None: a summary of protocol 6 or 7, or one read without it
    loaded: frozenset[str] = ALL_SECTIONS  # the sections that hold data; a reader may load fewer

    # Optional local acceleration. Pack additions never count as a core declaration.
    declarations: list[str] | None = field(default=None, compare=False, repr=False)

    @staticmethod
    def from_run(
        result: RunResult,
        graph: Graph,
        envelope: Envelope,
        scope: frozenset[str] = frozenset(),
        with_triples: bool = True,
        roots: tuple[Path, ...] = (),
        exceptions: ExceptionsFile | None = None,
        ledger: LedgerFile | None = None,
        touched: set[str] | None = None,
    ) -> ScanSummary:
        """`scope` names the modules whose couplings and witnesses move admission reads. `roots`
        are the run's policy and code roots, which text in the summary names relative to the repo;
        `exceptions` gives the review dates of the run's exception entries, `ledger` the ledger the
        run read. The summary keeps the message and site of the findings `check` prints
        (`is_shown`); `touched` names the paths and modules of a `--changed` run."""
        config = result.config
        portable = Portable.of(*roots)
        summary = ScanSummary(envelope=envelope, schema=SCHEMA_VERSION, lines=dict(result.scan), scope=scope)
        summary.builtins = ProjectPython.current().builtins_digest()
        fill_from_result(summary, result, config, portable, ledger)
        index = FindingIndex() if result.images is not None and touched is None else None
        summary.findings = StoredFindings(finding_rows(result, portable, touched, index))
        summary.findings.index = index
        if index is not None and result.images is not None and result.images.verify:
            paths = summary.findings.witness_paths(frozenset(result.runs))
            if {(rule, tuple(key)): set(files) for rule, key, files in index.paths} != paths:
                raise AssertionError("incorrect HEAD rename evidence")
        summary.labels = source_labels(result, summary.growth, summary.findings)
        summary.levels = {name: list(level.passing) for name, level in result.levels.items()}
        summary.level_failures = {
            name: {
                group: [BlockRecord.of(block, portable) for block in blocks] for group, blocks in level.blocks.items()
            }
            for name, level in result.levels.items()
        }
        for name, level in result.levels.items():
            failed = dict(level.failed_claims())
            summary.level_claims[name] = {
                group: (where, [portable.text(reason) for reason in failed.get(group, [])])
                for group, where in sorted(level.claims.items())
            }
            if level.claim_error:
                summary.claim_errors[name] = portable.text(level.claim_error)
        summary.exceptions = ExceptionsRecord.of(result.exceptions, exceptions)
        summary.modules = dict(graph.modules)
        if index is not None and isinstance(graph.symbols, NativeSymbols):
            summary.declarations = graph.symbols.names
        if with_triples:
            summary.triples = group_triples(result, graph)
            summary.with_triples = True
        couplings = CouplingScan(result, graph, scope)
        summary.couplings = couplings.counts()
        summary.witnesses = couplings.witnesses()
        summary.removals = removal_scan(result, graph, summary.findings)
        return summary

    def finding_keys(self) -> set[LineKey]:
        """The ledger key of every finding that no exception allows."""
        return self.findings.keys()

    def failed_claims(self) -> list[tuple[str, str, str, list[str]]]:
        """(level, group, where it claims the level, why it fails it) of each group that claims a
        level it does not pass, by level and group."""
        out = []
        for name, claims in sorted(self.level_claims.items()):
            for group, (where, reasons) in sorted(claims.items()):
                if reasons:
                    out.append((name, group, where, reasons))
        return out

    def failed(self) -> bool:
        """What `RunResult.failed` says of the run: a new finding of a rule that is not advisory,
        a ledger unequal to the scan, an exception problem, or a group that fails a level it claims."""
        violations = any(f.rule not in self.advisory for f in self.findings.with_status(FindingStatus.NEW))
        unequal = self.equality is not None and not self.equality.equal
        exceptions = bool(self.exceptions.stale or self.exceptions.problems)
        return violations or unequal or exceptions or bool(self.failed_claims() or self.claim_errors)

    def blocks(self) -> bool:
        """What `RunResult.blocking_incomplete` says of the run: an unknown that blocks."""
        return any(item.cause in (IncompleteCause.INTRODUCED, IncompleteCause.EXTRACTOR) for item in self.incomplete)

    def stale_findings(self) -> list[LineDiff]:
        """The ledger's stale lines of findings. A stale level line is a group that lost a level,
        which a person decides, so it is judged on its own."""
        if self.equality is None:
            return []
        return [diff for diff in self.equality.stale if not is_level_line(diff.key)]

    @property
    def unread(self) -> list[str]:
        """The sources the run could not read (see `UNREADABLE`): the summary is not the tree's."""
        return [item.key for item in self.incomplete if item.rule == UNREADABLE]

    @property
    def extractor_failed(self) -> bool:
        """Whether a producer, a provider or a reader failed in the run: the cause can be outside
        the run's inputs (memory, a full disk, a bug), so the summary may not be the tree's."""
        items = (*self.incomplete, *self.advisory_incomplete)
        return any(item.cause is IncompleteCause.EXTRACTOR for item in items)

    def obligations(self) -> dict[Obligation, list[str]]:
        out: dict[Obligation, list[str]] = {}
        for item in self.incomplete:
            out.setdefault((item.rule, item.key, item.reason), []).append(item.mark)
        return {obligation: sorted(marks) for obligation, marks in out.items()}

    def covers(self, scope: frozenset[str], triples: bool = False) -> bool:
        """Whether this summary's couplings answer move admission for renames within `scope`, and
        it lists triples when a reader needs them."""
        return scope <= self.scope and (self.with_triples or not triples)

    def to_json(self) -> dict[str, Any]:
        return {
            "protocol": PROTOCOL,
            "envelope": self.envelope.to_json(),
            "builtins": self.builtins,
            "schema": self.schema,
            "lines": {render_key(key): count for key, count in sorted(self.lines.items())},
            "growth": {
                rule: [column if isinstance(column, int) else list(column) for column in columns]
                for rule, columns in sorted(self.growth.items())
            },
            "labels": {name: dict(sorted(values.items())) for name, values in sorted(self.labels.items())},
            "docs": dict(sorted(self.docs.items())),
            "findings": self.findings.to_json(),
            "incomplete": [item.to_json() for item in self.incomplete],
            "advisory_incomplete": [item.to_json() for item in self.advisory_incomplete],
            "poison_origins": [list(origin) for origin in self.poison_origins],
            "triples": sorted(list(triple) for triple in self.triples),
            "with_triples": self.with_triples,
            "scope": sorted(self.scope),
            "couplings": [
                [rule, src, dst, kind, list(values), count]
                for (rule, src, dst, kind, values), count in sorted(self.couplings.items())
            ],
            "witnesses": {
                render_key(key): [[rule, src, dst, kind, list(values)] for rule, src, dst, kind, values in couplings]
                for key, couplings in sorted(self.witnesses.items())
            },
            "levels": self.levels,
            "level_failures": {
                name: {group: [block.to_json() for block in blocks] for group, blocks in failing.items()}
                for name, failing in self.level_failures.items()
            },
            "level_claims": {
                name: {group: [where, list(reasons)] for group, (where, reasons) in claims.items()}
                for name, claims in self.level_claims.items()
            },
            "claim_errors": self.claim_errors,
            "limits": [site.to_json() for site in self.limits],
            "equality": equality_to_json(self.equality),
            "exceptions": self.exceptions.to_json(),
            "advisory": sorted(self.advisory),
            "offered": sorted(self.offered),
            "modules": self.modules,
            "ledger": self.ledger,
            "removals": self.removals.to_json() if self.removals is not None else None,
        }

    @staticmethod
    def from_json(data: dict[str, Any]) -> ScanSummary:
        protocol = data.get("protocol", 0)
        if protocol not in READABLE_PROTOCOLS:
            readable = " and ".join(str(number) for number in sorted(READABLE_PROTOCOLS))
            raise ProtocolError(f"the summary speaks protocol {protocol}; this engine reads protocols {readable}")
        removals = data.get("removals")
        return ScanSummary(
            envelope=Envelope.from_json(data.get("envelope", {})),
            builtins=str(data.get("builtins", "")),
            schema=int(data.get("schema", 0)),
            lines={parse_key(text): int(count) for text, count in data.get("lines", {}).items()},
            growth={
                rule: tuple(column if isinstance(column, int) else (column[0], column[1]) for column in columns)
                for rule, columns in data.get("growth", {}).items()
            },
            labels={name: dict(values) for name, values in data.get("labels", {}).items()},
            docs=dict(data.get("docs", {})),
            findings=StoredFindings.loaded(data.get("findings", [])),
            incomplete=[IncompleteRecord.from_json(item) for item in data.get("incomplete", [])],
            advisory_incomplete=[IncompleteRecord.from_json(item) for item in data.get("advisory_incomplete", [])],
            poison_origins=[(str(path), int(line)) for path, line in data.get("poison_origins", [])],
            triples={(a, b, c, d) for a, b, c, d in data.get("triples", [])},
            with_triples=bool(data.get("with_triples", False)),
            scope=frozenset(data.get("scope", [])),
            couplings={
                (rule, src, dst, kind, tuple(values)): int(count)
                for rule, src, dst, kind, values, count in data.get("couplings", [])
            },
            witnesses={
                parse_key(text): [(rule, src, dst, kind, tuple(values)) for rule, src, dst, kind, values in couplings]
                for text, couplings in data.get("witnesses", {}).items()
            },
            levels={name: list(groups) for name, groups in data.get("levels", {}).items()},
            level_failures={
                name: {group: [BlockRecord.from_json(block) for block in blocks] for group, blocks in failing.items()}
                for name, failing in data.get("level_failures", {}).items()
            },
            level_claims={
                name: {group: (str(where), list(reasons)) for group, (where, reasons) in claims.items()}
                for name, claims in data.get("level_claims", {}).items()
            },
            claim_errors={name: str(error) for name, error in data.get("claim_errors", {}).items()},
            limits=[LimitSite.from_json(site) for site in data.get("limits", [])],
            equality=equality_from_json(data.get("equality")),
            exceptions=ExceptionsRecord.from_json(data.get("exceptions", {})),
            advisory=frozenset(data.get("advisory", [])),
            offered=frozenset(data.get("offered", [])),
            modules=dict(data.get("modules", {})),
            ledger=str(data.get("ledger", "")),
            removals=RemovalScan.from_json(removals) if isinstance(removals, dict) else None,
        )

    def to_sections(self) -> dict[str, dict[str, Any]]:
        if self.loaded != ALL_SECTIONS:
            raise ValueError(f"a summary that holds only {sorted(self.loaded)} cannot be written")
        data = self.to_json()
        return {name: {key: data[key] for key in keys} for name, keys in SUMMARY_SECTIONS.items()}

    @staticmethod
    def from_sections(parts: dict[str, dict[str, Any]]) -> ScanSummary:
        """A summary of the sections at hand; the envelope section is always one of them."""
        data: dict[str, Any] = {}
        for part in parts.values():
            data.update(part)
        summary = ScanSummary.from_json(data)
        summary.loaded = frozenset(parts)
        return summary

    def write(self, path: Path) -> None:
        """The whole summary as one zstd-compressed JSON file: what `scan` and `summary export` write."""
        self.to_sections()
        write_atomic(path, zstd.compress(orjson.dumps(self.to_json()), ZSTD_LEVEL))

    @staticmethod
    def read(path: Path) -> ScanSummary:
        try:
            data = orjson.loads(zstd.decompress(path.read_bytes()))
        except (OSError, zstd.ZstdError, orjson.JSONDecodeError) as error:
            raise ProtocolError(f"cannot read the summary {path}: {error}") from error
        if not isinstance(data, dict):
            raise ProtocolError(f"{path} is not a scan summary")
        try:
            return ScanSummary.from_json(data)
        except (TypeError, ValueError, KeyError, AttributeError) as error:
            raise ProtocolError(f"{path} is not a well-formed summary: {error}") from error


def context_text(contexts: Iterable[Context]) -> str:
    return "+".join(sorted(c.value for c in contexts)) or "prod"


def group_triples(result: RunResult, graph: Graph) -> set[Triple]:
    """(src group, dst group, kind, context) for every edge between two known groups (`[roles] group`).
    The link walks the edges, with the groups the labeler gives each graph module and each module an
    edge sits in."""
    group = result.config.roles.group
    if not group:
        return set()
    if not isinstance(graph, NativeGraph):
        raise TypeError("group edges are walked by the native link; this graph has none")
    labeler = result.labeler
    groups = {module: labeler.known_text(module, group) for module in graph.modules}

    # Most source modules are also destinations. A known absence counts as an answer.
    def source_groups(names: Iterable[str]) -> dict[str, str | None]:
        return {name: groups[name] if name in groups else labeler.known_text(name, group) for name in names}

    if result.images is None:
        sources = source_groups(graph.link.edge_modules())
        work_count("summary_edge_walks", graph.link.edge_count())
        rows = graph.link.group_edges(groups, sources)
    else:
        evaluator = labeler.answers()
        sources = source_groups(evaluator.source_names())
        # Source membership itself is an edge change. Only group values
        # and target-prefix membership affect a clean contribution.
        stamp = sha256(
            orjson.dumps((groups, {k: v for k, v in sources.items() if k not in groups}), option=orjson.OPT_SORT_KEYS)
        ).digest()
        image = RuleImage(b"group triples", [-31], result.images)
        rows, pages, visited, rebuilt = evaluator.triple_patch(groups, sources, stamp, image.page)
        image.save_from(pages)
        work_count("summary_edge_walks", visited)
        work_count("summary_triple_rebuild", int(rebuilt))
        if image.verify and set(rows) != set(graph.link.group_edges(groups, sources)):
            raise AssertionError("incorrect group contributions")
    sets = context_sets()
    return {(src, dst, kind, context_text(sets[bits])) for src, dst, kind, bits in rows}
