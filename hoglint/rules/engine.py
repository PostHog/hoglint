"""Runs every rule over one graph, then exceptions, then the ledger, then levels.

Order: rules that read only edges first, coverage after them (it reads other rules' findings),
levels last (they read every result). Nothing here deletes an edge.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from hoglint.config.loader import ConfigError
from hoglint.config.model import Config, RuleSpec
from hoglint.index import GraphIndex, index_of
from hoglint.ledger.equality import EqualityResult, check_equality
from hoglint.ledger.errors import EngineError
from hoglint.ledger.file import LedgerFile, LineKey, level_line
from hoglint.model import (
    SCHEMA_VERSION,
    Finding,
    FindingStatus,
    Graph,
    IncompleteCause,
    IncompleteKind,
    LimitSite,
    Outcome,
    RuleResult,
)
from hoglint.rule_inputs import RuleInputs
from hoglint.rules.base import (
    IncompleteItem,
    RuleContext,
    RuleRun,
    RuleType,
    context_class,
    labeler_class,
    rule_kinds,
    scoped_context_class,
)
from hoglint.rules.edges import EdgePrimitive, EntrypointPrimitive, SignaturePrimitive, UseShapePrimitive
from hoglint.rules.entities import CoveragePrimitive, EdgeInventory, EntityInventory, LayoutPrimitive
from hoglint.rules.exceptions import ExceptionReport, ExceptionsFile, apply_exceptions
from hoglint.rules.exports import ExportPrimitive
from hoglint.rules.graphs import CyclePrimitive, ReachPrimitive
from hoglint.rules.levels import LevelEvaluator, LevelResult
from hoglint.rules.overlays import overlays
from hoglint.rules.rule_store import RuleImages

if TYPE_CHECKING:
    from hoglint.native.labels import NativeLabeler

# Every source the run has no facts of is an incomplete item of this rule, keyed on its path: one
# the shell could not read (`read_error`), one that is not valid source text (`decode_error`), one
# the parser rejects (`syntax_error`), one that nests deeper than the extractor walks (`too_deep`).
# The file's `unparsed` edge stands for it, with the status and the parser's words. A repo keeps a
# deliberately broken file out with `[discovery] exclude`.
UNREADABLE = "source:unreadable"
READ_ERROR = "read_error"
TOO_DEEP = "too_deep"


def unreadable_reason(path: str, attrs: dict[str, str]) -> str:
    """Why a file has no facts, from its `unparsed` edge's attrs."""
    status = attrs.get("status", "")
    if status == READ_ERROR:
        return f"{path} could not be read, so its facts are missing"
    error = attrs.get("error", "")
    if status == TOO_DEEP:
        return f"{path} nests too deep to walk ({error}), so its facts are missing"
    detail = f"{status}, {error}" if error else status
    return f"{path} could not be parsed ({detail}), so its facts are missing"


# Every literal path of an assignment that no file has, and every symbol an assignment or an export
# names that no symbol has, is an incomplete item of this rule: the labels it sets are missing. So is
# a `[discovery] reference_names` entry that is no definition the link can resolve: no use of it
# would ever be an edge.
STALE_NAMES = "config:stale-name"
GLOB_CHARACTERS = frozenset("*?[{")

# Every `[discovery] external` package that the project's Python (hoglint/project_python.py) does
# not have installed is an incomplete item of this rule: the run reads none of its sources, so names it
# re-exports and classes that go on through it resolve otherwise than where it is installed.
MISSING_EXTERNALS = "config:missing-external"

# Every call of a registry's loader that names no `[registries]` entry of that loader, or names it
# by a value the link cannot read, is an incomplete item of this rule: which modules it loads is
# unknown, so no registry label reaches them.
UNDECLARED_REGISTRIES = "config:undeclared-registry"


def provider_rule(name: str) -> str:
    """The rule of a provider that failed: one incomplete item of it says why."""
    return f"provider:{name}"


def run_level_rules(config: Config) -> tuple[str, ...]:
    """The rules every run makes from the config and the whole tree, not from one file: their
    items belong to no file, so every run makes them again."""
    return (
        STALE_NAMES,
        MISSING_EXTERNALS,
        UNDECLARED_REGISTRIES,
        UNREADABLE,
        *(provider_rule(name) for name in sorted(config.providers)),
    )


class StaleNames:
    """The names the config writes out in full, checked against the tree: the config loads before
    the tree is read, so only a run can tell that one names nothing."""

    def __init__(self, config: Config, labeler: NativeLabeler) -> None:
        self.config = config
        self.labeler = labeler
        self.graph = labeler.graph
        self.modules = labeler.graph.modules
        self.facts = labeler.facts

    def items(self) -> list[IncompleteItem]:
        out: list[IncompleteItem] = []
        unmatched = self.labeler.unmatched_globs()
        for entry, assignment in enumerate(self.config.assigns):
            if assignment.expected:
                out.extend(self.paths_items("match", entry, assignment.match, assignment.label(), unmatched))
                out.extend(
                    self.paths_items("except_paths", entry, assignment.except_paths, assignment.label(), unmatched)
                )
            if assignment.symbols is not None:
                out.extend(
                    self.item(name, f"{name} is named by {assignment.label()} but no symbol has it")
                    for name in assignment.symbols.names
                    if not self.known(name)
                )
        for entry, export in enumerate(self.config.exports.values()):
            if export.expected:
                out.extend(self.paths_items("exports", entry, export.paths, export.label(), unmatched))
            out.extend(
                self.item(name, f"{name} is named by {export.label()} but no symbol has it")
                for name in export.symbols
                if not self.known(name)
            )
        for entry, zone in enumerate(self.config.zones.zones):
            if zone.expected:
                out.extend(self.paths_items("zones", entry, zone.paths, zone.label(), unmatched))
        for name, found in self.reference_definitions():
            if found is None:
                out.append(self.item(name, f"{name} is named by [discovery] reference_names but no symbol has it"))
            elif found != name:
                reason = f"{name} is named by [discovery] reference_names but is a re-export of {found}, which its uses resolve to"
                out.append(self.item(name, reason))
        return out

    def paths_items(
        self, kind: str, entry: int, paths: tuple[str, ...], label: str, unmatched: set[tuple[str, int, int]]
    ) -> list[IncompleteItem]:
        """A path or glob of the entry that matches no file: the labels it sets reach nothing, so
        the rules that read them judge nothing. The native labels match every glob."""
        out = []
        for at, path in enumerate(paths):
            if (kind, entry, at) not in unmatched:
                continue
            missing = "no file has it" if GLOB_CHARACTERS.isdisjoint(path) else "matches no file"
            out.append(self.item(path, f"{path} is named by {label} but {missing}"))
        return out

    def known(self, name: str) -> bool:
        return self.facts.has(name) or name in self.modules

    def reference_definitions(self) -> list[tuple[str, str | None]]:
        """Each `[discovery] reference_names` entry with the definition the link resolves it to
        (behind any re-export), or None when it names nothing. A third-party name resolves when
        `[discovery] external` reads its package."""
        link = getattr(self.graph, "link", None)
        if link is None:
            raise EngineError("rules run in the native evaluator only: link the graph natively first")
        found: list[tuple[str, str | None]] = link.reference_definitions()
        return found

    @staticmethod
    def item(key: str, reason: str) -> IncompleteItem:
        return IncompleteItem(STALE_NAMES, key, reason, kind=IncompleteKind.STALE_NAME)


def limit_sites(graph: Graph) -> list[LimitSite]:
    """The sites where a written limit of the watched reading applies (`limit_sites` of the native
    link), sorted by path and line. None without the `escapes` facts: no rule reads the items."""
    link = getattr(graph, "link", None)
    if link is None:
        raise EngineError("rules run in the native evaluator only: link the graph natively first")
    return [LimitSite(*site) for site in link.limit_sites()]


def poison_origins(graph: Graph) -> list[tuple[str, int]]:
    """(path, line) of each line whose change may reach every name of every module
    (`poison_origins` of the native link): with one, no module's names are read."""
    link = getattr(graph, "link", None)
    if link is None:
        raise EngineError("rules run in the native evaluator only: link the graph natively first")
    found: list[tuple[str, int]] = link.poison_origins()
    return found


def item_wrappers(graph: Graph) -> list[tuple[str, str]]:
    """(item file, wrapper file) of each first-party wrapper limit 12 trusts on a decorated item
    (`item_wrappers` of the native link)."""
    link = getattr(graph, "link", None)
    if link is None:
        raise EngineError("rules run in the native evaluator only: link the graph natively first")
    return [(item, wrapper) for item, wrapper in link.item_wrappers()]


class RegistryCalls:
    """The calls of a registry's loader whose name no `[registries]` entry of that loader declares,
    or that the link cannot read (`registry_calls` of the native link). The link records them while
    it still has the fact rows; one item per call site, loader and name."""

    def __init__(self, labeler: NativeLabeler) -> None:
        self.graph = labeler.graph

    def items(self) -> list[IncompleteItem]:
        link = getattr(self.graph, "link", None)
        if link is None:
            raise EngineError("rules run in the native evaluator only: link the graph natively first")
        out: dict[str, IncompleteItem] = {}
        for path, line, loader, name, literal in link.registry_calls():
            key = f"{path}|{loader}|{name}"
            if key not in out:
                out[key] = self.item(key, path, line, loader, name, literal)
        return list(out.values())

    @staticmethod
    def item(key: str, path: str, line: int, loader: str, name: str, literal: bool) -> IncompleteItem:
        if literal:
            reason = (
                f"{path}:{line} calls {loader}({name!r}), and no [registries.<name>] entry of that loader "
                f"declares its module: the modules it loads are unknown until a [registries.<name>] entry names them"
            )
            return IncompleteItem(UNDECLARED_REGISTRIES, key, reason, kind=IncompleteKind.UNDECLARED_REGISTRY)
        reason = (
            f"{path}:{line} calls {loader} with a name hoglint cannot read ({name}): the modules it loads are "
            f"unknown; the call needs a literal name, and the name a [registries.<name>] entry"
        )
        return IncompleteItem(UNDECLARED_REGISTRIES, key, reason, kind=IncompleteKind.NOT_MODELLED)


# Every rule type, one per mode, in the order the test generator draws them.
RULE_TYPES: tuple[type[RuleType], ...] = (
    EdgePrimitive,
    EntrypointPrimitive,
    UseShapePrimitive,
    SignaturePrimitive,
    ExportPrimitive,
    ReachPrimitive,
    CyclePrimitive,
    LayoutPrimitive,
    CoveragePrimitive,
    EdgeInventory,
    EntityInventory,
)
PRIMITIVES: dict[str, type[RuleType]] = {cls.PRIMITIVE: cls for cls in RULE_TYPES if not cls.MODE_KEY}


def rule_type(primitive: str, classify: bool) -> type[RuleType] | None:
    """The class that runs a rule of `primitive`, None for no primitive. An inventory over edges
    (`classify`) and one over entities (`exactly_one`) share a name in config but not a shape."""
    if primitive == "inventory":
        return EdgeInventory if classify else EntityInventory
    return PRIMITIVES.get(primitive)


def primitive_of(spec: RuleSpec) -> type[RuleType]:
    """The class that runs a rule."""
    found = rule_type(spec.primitive, bool(spec.classify))
    assert found is not None, spec.primitive
    return found


def counted_lines(result: RunResult, config: Config) -> dict[LineKey, int]:
    """Counted rows per ledger line of the run, before any presence clamp: counted per identity
    place, in the order of each identity's first row."""
    lines: dict[LineKey, int] = {}
    for rule_id, run in result.runs.items():
        spec = config.rules.get(rule_id)
        if spec is None or not spec.ledger:
            continue
        identities = run.findings.identities
        for place, n in Counter(run.findings.counted_places()).items():
            key = (rule_id, identities[place])
            lines[key] = lines.get(key, 0) + n
    return lines


@dataclass(frozen=False, slots=True)
class RunResult:
    config: Config
    labeler: NativeLabeler
    runs: dict[str, RuleRun] = field(default_factory=dict)
    levels: dict[str, LevelResult] = field(default_factory=dict)
    exceptions: ExceptionReport = field(default_factory=ExceptionReport)
    scan: dict[LineKey, int] = field(default_factory=dict)
    equality: EqualityResult | None = None
    ledger: LedgerFile | None = None
    # Where a written limit of the watched reading applies: listed, never blocking.
    limits: list[LimitSite] = field(default_factory=list)
    # Each line that leaves the names of every module unread, as (path, line), sorted.
    poison_origins: list[tuple[str, int]] = field(default_factory=list)
    # (item file, wrapper file) of each first-party wrapper limit 12 trusts: watched with the item.
    wrappers: list[tuple[str, str]] = field(default_factory=list)

    images: RuleImages | None = field(default=None, repr=False, compare=False)

    def findings(self) -> list[Finding]:
        return [finding for run in self.runs.values() for finding in run.findings]

    def advisory(self, rule: str) -> bool:
        spec = self.config.rules.get(rule)
        return spec is not None and spec.report == "advisory"

    def violations(self) -> list[Finding]:
        """New findings of rules that are not advisory: the few rows a check prints."""
        return [
            run.findings.finding(row)
            for rule, run in self.runs.items()
            if not self.advisory(rule)
            for row in run.findings.rows_with(FindingStatus.NEW)
        ]

    def unowned(self) -> set[IncompleteItem]:
        """The unknowns of a rule a level requires that no group of the level owns (in core, say).
        They block no group, so they count as unknowns of a blocking rule, advisory or not."""
        return {item for level in self.levels.values() for item in level.unowned}

    def incomplete(self) -> list[IncompleteItem]:
        """The unknowns that a change is judged on: a new one blocks its author."""
        unowned = self.unowned()
        return [
            item
            for run in self.runs.values()
            for item in run.incomplete
            if not self.advisory(item.rule) or item in unowned
        ]

    def advisory_incomplete(self) -> list[IncompleteItem]:
        """The other unknowns of advisory rules: they never block, and the report still shows them,
        so a new unknown of an advisory rule does not go dark."""
        unowned = self.unowned()
        return [
            item
            for run in self.runs.values()
            for item in run.incomplete
            if self.advisory(item.rule) and item not in unowned
        ]

    def blocking_incomplete(self) -> list[IncompleteItem]:
        return [
            item for item in self.incomplete() if item.cause in (IncompleteCause.INTRODUCED, IncompleteCause.EXTRACTOR)
        ]

    def claims_failed(self) -> bool:
        """A group claims a level it fails, or a level's claims cannot be read."""
        return any(level.claim_failed for level in self.levels.values())

    def failed(self) -> bool:
        equality_failed = self.equality is not None and not self.equality.equal
        exceptions_failed = self.exceptions.stale or self.exceptions.problems
        return bool(self.violations() or equality_failed or exceptions_failed or self.claims_failed())

    def exit_code(self) -> int:
        if self.blocking_incomplete():
            return 2
        return 1 if self.failed() else 0

    def rule_results(self) -> list[RuleResult]:
        out = []
        for rule_id, run in self.runs.items():
            new = [f for f in run.findings if f.status is FindingStatus.NEW]
            outcome = Outcome.INCOMPLETE if run.incomplete else Outcome.VIOLATIONS if new else Outcome.CLEAN
            out.append(
                RuleResult(rule_id, outcome, list(run.findings), [(item.cause, item.reason) for item in run.incomplete])
            )
        return out


class ScopeLines(Protocol):
    """Where a scoped run's ledger counts come from: its fresh rows plus the counts of the files it
    did not judge (the quick check's `IndexCounts`)."""

    def count(self, result: RunResult, ctx: RuleContext) -> dict[LineKey, int]: ...

    def restricted(self, ledger: LedgerFile) -> LedgerFile: ...


@dataclass(frozen=True)
class EngineScope:
    """A run that judges part of the graph, as the quick check does. `sources`: the modules whose
    edges are judged. `places`: the paths whose run-level items, limits and wrappers count; the
    full run the index came from judged the others. `deferred`: the rules that run nothing, with
    why. `lines`: where the ledger counts come from. `trace`: whether the evaluator keeps the
    symbol page a patch writes. Levels, stale names and the expected-kind checks read the whole
    graph, so a scoped run runs none of them."""

    sources: frozenset[str]
    places: frozenset[str]
    deferred: Mapping[str, str]
    lines: ScopeLines
    trace: bool = False


class Engine:
    """The rules, the exceptions, the ledger and the levels over one graph, or over part of it
    (`scope`). `inputs` are what the shell captured for the run (`RuleInputs`): the day, the
    providers, the coverage inputs, the classification files and the run's files; nothing here
    reads a file, the clock or the interpreter's packages of its own."""

    def __init__(
        self,
        config: Config,
        graph: Graph,
        inputs: RuleInputs,
        index: GraphIndex | None = None,
        scope: EngineScope | None = None,
    ) -> None:
        self.config = config
        self.graph = graph
        self.inputs = inputs
        index = index or index_of(graph)
        self.labeler = labeler_class(index)(config, graph, inputs.providers, index)
        self.scope = scope
        # A scoped run's rule context: its caller reads the labelled modules and the symbol page.
        self.ctx: RuleContext | None = None

    def placed(self, path: str) -> bool:
        """Whether a run-level item, limit or wrapper at `path` belongs to this run."""
        return self.scope is None or path in self.scope.places

    def deferred(self, spec: RuleSpec) -> str:
        """Why the run leaves `spec` out, or "" when it runs it."""
        return self.scope.deferred.get(spec.id, "") if self.scope is not None else ""

    def failed_producers(self, spec: RuleSpec) -> list[str]:
        """A producer named in `requires` (any version), or one that would have made an edge kind the
        rule reads, a coverage rule's edge covers included."""
        kinds = set(rule_kinds(spec, self.config.views))
        every_kind = False
        if spec.primitive == "coverage":
            covered = CoveragePrimitive.cover_kinds(spec)
            every_kind = covered is None
            kinds |= covered or set()
        out = []
        for name, failure in sorted(self.graph.failed_producers.items()):
            if name.partition("@")[0] in spec.requires or every_kind or failure.kinds & kinds:
                out.append(f"producer {name} failed: {failure.reason}")
        return out

    def empty_expected_kinds(self) -> set[str]:
        """Kinds marked `expected` that no symbol matched: whatever produces them found nothing."""
        symbols = self.graph.symbols
        return {
            name
            for name, spec in self.config.kinds.items()
            if spec.expected and not any(symbol in symbols for symbol in self.labeler.kind_members(spec))
        }

    def kinds_read(self, spec: RuleSpec) -> set[str]:
        """Kind names a rule compares against, and for an export rule the kinds its shapes name."""
        out: set[str] = set()
        for selector in (spec.from_, spec.select, spec.deny, spec.allow, spec.require, spec.unless):
            if selector is not None:
                out |= selector.compared_values("kind")
        if spec.primitive == "export":
            for name in spec.exports or tuple(self.config.exports):
                policy = self.config.shapes[self.config.exports[name].shape]
                out |= {*policy.deny, *policy.data, *policy.allow}
        return out

    def missing_kinds(self, spec: RuleSpec, empty: set[str]) -> list[str]:
        return [
            f"kind {kind} matched no symbol, but [kinds] marks it expected"
            for kind in sorted(self.kinds_read(spec) & empty)
        ]

    def raise_conflicts(self, ctx: RuleContext) -> None:
        """Stops the run with every label set two ways that it met so far, as the evaluator
        words them (D44, D168). A conflict is met only where something reads the label, and each
        evaluator call gives back what it met (`NativeLabeler.ask`). It runs before the rules, on
        the conflicts found whatever is read, then once after all the rules, once after the runs
        added after them (providers, stale names and the like), and once after the levels."""
        if self.labeler.conflicts:
            raise ConfigError(sorted(set(self.labeler.conflicts)))

    def rule_context(self) -> RuleContext:
        index = self.labeler.index
        if self.scope is None:
            return context_class(index)(self.config, self.graph, self.labeler, self.inputs)
        self.ctx = scoped_context_class(index)(self.config, self.graph, self.labeler, self.inputs, self.scope)
        return self.ctx

    @staticmethod
    def add_incomplete_run(ctx: RuleContext, rule_id: str, items: list[IncompleteItem]) -> None:
        """A run of a rule no config declares that holds only incomplete items."""
        run = RuleRun(RuleSpec(rule_id, "layout", ledger=False))
        run.incomplete.extend(items)
        ctx.results[rule_id] = run

    def run_rules(self, ctx: RuleContext | None = None) -> dict[str, RuleRun]:
        """Every rule's run."""
        ctx = ctx or self.rule_context()
        ctx.find_conflicts()
        self.raise_conflicts(ctx)
        empty = self.empty_expected_kinds() if self.scope is None else set()
        ordered = sorted(self.config.rules.values(), key=lambda spec: spec.primitive == "coverage")
        served = [spec for spec in ordered if not self.deferred(spec)]
        failed = {spec.id: self.failed_producers(spec) + self.missing_kinds(spec, empty) for spec in served}
        ctx.prepare([spec for spec in served if not failed[spec.id]])
        for spec in ordered:
            if self.deferred(spec):
                ctx.results[spec.id] = RuleRun(spec)
                continue
            failures = failed[spec.id]
            if failures:
                run = RuleRun(spec)
                run.incomplete.extend(
                    IncompleteItem(
                        spec.id, reason, reason, (), IncompleteCause.EXTRACTOR, kind=IncompleteKind.PRODUCER_FAILED
                    )
                    for reason in failures
                )
                ctx.results[spec.id] = run
                continue
            ctx.results[spec.id] = primitive_of(spec)(ctx, spec).evaluate()
        self.raise_conflicts(ctx)
        self.run_level_items(ctx)
        self.raise_conflicts(ctx)
        return ctx.results

    def run_level_items(self, ctx: RuleContext) -> None:
        """The items no rule makes. A scoped run keeps those placed in its paths and the ones
        with no place, which never block a staged line (row 21)."""
        for name in sorted(self.labeler.providers.failures):
            rule_id = provider_rule(name)
            reason = f"provider {name} failed: {self.labeler.providers.failures[name]}"
            self.add_incomplete_run(
                ctx,
                rule_id,
                [
                    IncompleteItem(
                        rule_id, reason, reason, (), IncompleteCause.EXTRACTOR, kind=IncompleteKind.PRODUCER_FAILED
                    )
                ],
            )
        if self.scope is None:
            stale = StaleNames(self.config, self.labeler).items()
            if stale:
                self.add_incomplete_run(ctx, STALE_NAMES, stale)
        missing = [
            IncompleteItem(MISSING_EXTERNALS, package, reason, kind=IncompleteKind.PRODUCER_FAILED)
            for package, reason in self.inputs.missing_externals
        ]
        if missing:
            self.add_incomplete_run(ctx, MISSING_EXTERNALS, missing)
        registry_calls = [
            item for item in RegistryCalls(self.labeler).items() if self.placed(item.key.partition("|")[0])
        ]
        if registry_calls:
            self.add_incomplete_run(ctx, UNDECLARED_REGISTRIES, registry_calls)
        unread = {
            edge.site.path: dict(edge.attrs) for edge in self.graph.by_kind("unparsed") if self.placed(edge.site.path)
        }
        if unread:
            items: list[IncompleteItem] = []
            for path, attrs in sorted(unread.items()):
                reason = unreadable_reason(path, attrs)
                items.append(
                    IncompleteItem(
                        UNREADABLE, path, reason, (), IncompleteCause.EXTRACTOR, kind=IncompleteKind.UNREADABLE
                    )
                )
            self.add_incomplete_run(ctx, UNREADABLE, items)

    def evaluate(
        self,
        ledger: LedgerFile | None = None,
        exceptions: ExceptionsFile | None = None,
        rewrite_ledger: bool = False,
    ) -> RunResult:
        """One run. With `rewrite_ledger`, findings and levels are judged against the ledger this
        run writes (its own scan), so the next check over the same code finds that ledger equal."""
        ctx = self.rule_context()
        result = RunResult(self.config, self.labeler, self.run_rules(ctx))
        if self.scope is not None:
            return self.evaluate_scoped(ctx, result, ledger, exceptions)
        result.limits = limit_sites(self.graph)
        result.poison_origins = poison_origins(self.graph)
        result.wrappers = item_wrappers(self.graph)
        if self.inputs.images is not None and self.inputs.delta is not None:
            result.images = self.inputs.images
            result.exceptions, result.scan = overlays(result.runs, exceptions, self.inputs.images)
            if self.inputs.images.verify:
                expected = {k: bytes(run.findings.allowed) for k, run in result.runs.items()}
                for run in result.runs.values():
                    run.findings.allowed = bytearray(len(run.findings))
                reference = apply_exceptions(result.runs, exceptions) if exceptions else ExceptionReport()
                if (
                    reference != result.exceptions
                    or expected != {k: bytes(run.findings.allowed) for k, run in result.runs.items()}
                    or list(result.scan.items()) != list(self.scan_lines(result).items())
                ):
                    raise AssertionError("keyed exceptions or scan lines differ")
        else:
            if exceptions is not None:
                result.exceptions = apply_exceptions(result.runs, exceptions)
            result.scan = self.scan_lines(result)
        if rewrite_ledger:
            ledger = LedgerFile(SCHEMA_VERSION, exists=True)
        if ledger is not None:
            self.mark_accepted(result, ledger.lines if not rewrite_ledger else result.scan)
        for name, spec in self.config.levels.items():
            level = LevelEvaluator(spec, self.labeler, result.runs, self.inputs).evaluate()
            result.levels[name] = level
            for group in level.passing:
                result.scan[level_line(name, group)] = 1
        self.raise_conflicts(ctx)
        ctx.record_rule_reads()
        if rewrite_ledger and ledger is not None:
            ledger.lines = dict(result.scan)
            result.ledger = ledger
        if ledger is not None:
            result.equality = check_equality(result.scan, ledger, SCHEMA_VERSION)
        return result

    def evaluate_scoped(
        self,
        ctx: RuleContext,
        result: RunResult,
        ledger: LedgerFile | None,
        exceptions: ExceptionsFile | None,
    ) -> RunResult:
        """The rest of a scoped run: the exceptions, then the ledger over the lines it judges."""
        assert self.scope is not None
        lines = self.scope.lines
        result.limits = [site for site in limit_sites(self.graph) if self.placed(site.path)]
        # Not only the placed ones: a line in any file leaves the names this run reads unread.
        result.poison_origins = poison_origins(self.graph)
        result.wrappers = [pair for pair in item_wrappers(self.graph) if self.placed(pair[0])]
        if exceptions is not None:
            result.exceptions = apply_exceptions(result.runs, exceptions)
        result.scan = lines.count(result, ctx)
        if ledger is not None:
            self.mark_accepted(result, ledger.lines)
            result.equality = check_equality(result.scan, lines.restricted(ledger), SCHEMA_VERSION)
        self.raise_conflicts(ctx)
        ctx.record_rule_reads()
        return result

    def scan_lines(self, result: RunResult) -> dict[LineKey, int]:
        """The ledger lines of the run: a counted rule's count, any other rule's presence (1)."""
        return {
            key: n if self.config.rules[key[0]].counted else 1 for key, n in counted_lines(result, self.config).items()
        }

    def mark_accepted(self, result: RunResult, recorded: dict[LineKey, int]) -> None:
        """A new finding is accepted when the ledger records at least as many as the scan counts.
        That is a property of its identity: a row is accepted when its identity is, unless an
        exception allows it or the ledger may not hold it (`FindingTable.status`)."""
        for rule_id, run in result.runs.items():
            accepted = []
            for place, identity in enumerate(run.findings.identities):
                key = (rule_id, identity)
                if key in recorded and recorded[key] >= result.scan.get(key, 0):
                    accepted.append(place)
            run.findings.accept(accepted)
