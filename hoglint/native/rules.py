"""Rules over the native graph: rule evaluation by the native evaluator, and its rows worded.

The evaluator (src/link/rules) judges every edge of a rule on its own, per destination, from a
plan of the config (`hoglint.native.plan`). Edge, entrypoint, use-shape, signature and inventory
rules come back as rows that hold what a message names: the rule's Python class words each row
(`EdgeRule.report`). Cycle and reach rules take their pairs and their search.
"""

from __future__ import annotations

from array import array
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from functools import cached_property
from hashlib import sha256
from typing import Any, TypeVar

import orjson

from hoglint.config.model import Config, CoverSpec, RuleSpec
from hoglint.core.work import count
from hoglint.index import DECL_NAMES, MODULE_SCOPE, ClassMaps, GraphIndex, Memo, SymbolFacts
from hoglint.model import Edge, Finding, FindingDetail, Graph, Owners, Shown, WitnessRow, owner_module
from hoglint.native.bridge import engine_errors, import_module
from hoglint.native.graph import SYMBOL_KINDS, NativeGraph, NativeSymbols
from hoglint.native.labels import NativeLabeler
from hoglint.native.plan import RulePlan
from hoglint.rule_inputs import RuleInputs
from hoglint.rules.base import (
    EdgeRule,
    Endpoint,
    Judgment,
    RuleContext,
    RuleRun,
    RuleType,
    Seen,
    named_seen,
    subjects_of,
)
from hoglint.rules.engine import EngineScope, primitive_of
from hoglint.rules.entities import CoveragePrimitive, EdgeInventory, EntityRule
from hoglint.rules.exports import ExportPrimitive
from hoglint.rules.graphs import CyclePrimitive, CycleRow, Found, ReachPrimitive
from hoglint.rules.rule_store import RuleImage, policy
from hoglint.selectors import Truth

T = TypeVar("T")


class LazyModules(Mapping[str, Any]):
    """module -> a value made on first read from `make`."""

    def __init__(self, modules: list[str], make: Any) -> None:
        self.modules = modules
        self.known = frozenset(modules)
        self.make = make
        self.made: dict[str, Any] = {}

    def __getitem__(self, module: str) -> Any:
        if module not in self.known:
            raise KeyError(module)
        if module not in self.made:
            self.made[module] = self.make(module)
        return self.made[module]

    def __iter__(self) -> Iterator[str]:
        return iter(self.modules)

    def __len__(self) -> int:
        return len(self.modules)

    def __contains__(self, module: object) -> bool:
        """Membership with no value made: `Mapping.__contains__` would make it."""
        return module in self.known


class NativeSymbolFacts(SymbolFacts):
    """SymbolFacts from the link's inherit and decorate facts: one edge table, core and pack.
    Facts are read from the symbol columns (`NativeSymbols.fact`), with no dict per read. The
    bases of the third-party classes the link read from their sources come from the link too, so
    ancestry, and every kind read from it, is the evaluator's (src/link/rules/symbols.rs)."""

    def __init__(self, graph: NativeGraph) -> None:
        super().__init__(graph, [], [])
        symbols: Any = graph.symbols
        self.columns: NativeSymbols = symbols
        self.link = graph.link

    @cached_property
    def class_maps(self) -> ClassMaps:
        """Only Python class queries need these rows. The native evaluator reads
        the link directly, and symbol membership uses the columns alone."""
        maps = ClassMaps()
        for owner, surface, names, _, called, resolved, classes in self.link.class_facts("inherit", "class"):
            maps.add_base(owner, self.base_names(surface, names, called, resolved, classes))
        for name, found in self.link.outside_bases():
            maps.base_map.setdefault(name, found)
        for owner, surface, names, frozen, _, _, _ in self.link.class_facts("decorate", "decorated"):
            maps.add_decorator(owner, surface, names, frozen)
        return maps

    def declared_class(self, symbol: str) -> bool:
        return self.columns.core_kind(symbol) == "class"

    def get(self, symbol: str, key: str) -> str:
        return self.columns.fact(symbol, key)

    def decl(self, symbol: str) -> str:
        raw = self.columns.fact(symbol, "decl") or self.columns.fact(symbol, "kind")
        return DECL_NAMES.get(raw, raw)

    def with_decl(self, decl: str) -> list[str]:
        """The core's symbols with the declaration from the kind column, merged in order with the
        symbols whose facts packs wrote."""
        kinds = [kind for kind in SYMBOL_KINDS if DECL_NAMES.get(kind, kind) == decl]
        core = set(self.columns.core_with_kinds(kinds))
        added = {name for name in self.columns.added if self.decl(name) == decl}
        return [name for name in self.columns if name in core or name in added]

    def find_decl(self, decl: str) -> bool:
        """Whether any symbol has the declaration, with no list of them made."""
        kinds = [kind for kind in SYMBOL_KINDS if DECL_NAMES.get(kind, kind) == decl]
        if self.columns.core_with_kinds(kinds):
            return True
        return any(self.decl(name) == decl for name in self.columns.added)


class RowEdges:
    """The edges of a rule's rows, by id, all made on the first read of any, and what a stored
    summary keeps of them, all read on the first read of any: a reader of one finding's witness
    reads most of them."""

    __slots__ = ("core", "encoded", "ids", "made", "rows")

    def __init__(self, core: Any, ids: array[int]) -> None:
        self.encoded: bytes | None = None
        self.core = core
        self.ids = ids
        self.made: dict[int, Edge] | None = None
        self.rows: dict[int, WitnessRow] | None = None

    def edge(self, edge_id: int) -> Edge:
        if self.made is None:
            self.made = dict(zip(self.ids, self.core.get(self.ids), strict=True))
        return self.made[edge_id]

    def witness_rows(self) -> dict[int, WitnessRow]:
        if self.rows is None:
            found = (
                self.core.link.witness_rows(self.ids.tobytes())
                if self.encoded is None
                else orjson.loads(b"[" + self.encoded.replace(b"\n", b",") + b"]")
            )
            self.rows = {
                at: (kind, path, line, column, surface, tuple(targets))
                for at, (kind, path, line, column, surface, targets) in zip(self.ids, found, strict=True)
            }
        return self.rows

    def row(self, edge_id: int) -> WitnessRow:
        return self.witness_rows()[edge_id]


class EdgeHandle:
    """A row's edge, by id (`model.EdgeRef`): made when something reads it."""

    __slots__ = ("edge_id", "edges")

    def __init__(self, edges: RowEdges, edge_id: int) -> None:
        self.edges = edges
        self.edge_id = edge_id

    def get(self) -> Edge:
        return self.edges.edge(self.edge_id)

    def row(self) -> WitnessRow:
        return self.edges.row(self.edge_id)


class RowDetail:
    """The detail of a finding whose message the evaluator's row holds: the site and witness
    are its edge's, made when something reads them."""

    __slots__ = ("handle", "made", "message")

    def __init__(self, message: str, handle: EdgeHandle) -> None:
        self.message = message
        self.handle = handle
        self.made: FindingDetail | None = None

    def get(self) -> FindingDetail:
        if self.made is None:
            edge = self.handle.get()
            self.made = FindingDetail(self.message, edge.site, (edge,))
        return self.made


class Worded:
    """The detail of a finding the evaluator found: the rule words it from the row when something
    reads the message, site or witnesses."""

    __slots__ = ("at", "made", "rows")

    def __init__(self, rows: JudgedRows, at: int) -> None:
        self.rows = rows
        self.at = at
        self.made: FindingDetail | None = None

    def get(self) -> FindingDetail:
        if self.made is None:
            rows, at = self.rows, self.at
            seen = rows.seen(at, rows.handle(at).get())
            self.made = rows.rule.worded(seen, rows.judgment(at)).findings[0].detail.get()
        return self.made


def distinct_ids(ids: Iterable[int]) -> array[int]:
    """Edge ids, each once, in the order first seen, as the link reads them."""
    return array("I", dict.fromkeys(ids))


def u32s(raw: bytes) -> array[int]:
    out = array("I")
    out.frombytes(raw)
    return out


class JudgedRows:
    """A judged rule's rows as the evaluator gives them (`Rules.judge`): columns, with each
    judgment, identity, module and text once. The rows whose judgment the rule takes as a finding
    (`EdgeRule.found`) are a `RowColumns` source of the rule's table: a `Finding` is made for one of them
    only when a reader asks for it."""

    __slots__ = (
        "alone",
        "alone_edges",
        "alone_set",
        "ctx",
        "dst_at",
        "dst_symbol_at",
        "edges",
        "found",
        "identities",
        "identity_at",
        "judgment_at",
        "judgments",
        "label_at",
        "ledgerable",
        "modules",
        "no_place",
        "offer_at",
        "origin_at",
        "render_keys",
        "row_edges",
        "rule",
        "src_at",
        "src_symbol_at",
        "targets",
        "texts",
        "unknown",
        "unknown_at",
    )

    def __init__(self, ctx: NativeRuleContext, rule: EdgeRule, raw: tuple[Any, ...]) -> None:
        edges, targets, names, judgment_at, identities, identity_at, modules, src_at, dst_at, words = raw
        texts, src_symbol_at, dst_symbol_at, label_at, unknown_at, offer_at, origin_at = words
        self.ctx = ctx
        self.rule = rule
        self.edges = u32s(edges)
        self.targets = u32s(targets)
        with engine_errors():
            self.judgments = [Judgment(name) for name in names]
        self.judgment_at = u32s(judgment_at)
        self.identities: list[tuple[str, ...]] = [tuple(identity) for identity in identities]
        self.identity_at = u32s(identity_at)
        self.modules: list[str] = modules
        self.src_at = u32s(src_at)
        self.dst_at = u32s(dst_at)
        self.texts: list[str] = texts
        self.src_symbol_at = u32s(src_symbol_at)
        self.dst_symbol_at = u32s(dst_symbol_at)
        self.label_at = u32s(label_at)
        self.unknown_at = u32s(unknown_at)
        self.offer_at = u32s(offer_at)
        self.origin_at = u32s(origin_at)
        self.no_place: int = import_module().NO_PLACE
        self.found = rule.found()
        flags = [rule.flags(judgment) if judgment in self.found else (False, False) for judgment in self.judgments]
        self.ledgerable = bytes([flags[at][0] for at in self.judgment_at])
        self.unknown = bytes([flags[at][1] for at in self.judgment_at])
        self.row_edges: RowEdges | None = None
        # The rows whose judgment the rule words by its own `report`, in order: few or none.
        places = {at for at, judgment in enumerate(self.judgments) if judgment not in self.found}
        self.alone = [row for row, at in enumerate(self.judgment_at) if at in places] if places else []
        self.alone_set = frozenset(self.alone)
        # The edges of the rows the rule reports by its own `report`, by id.
        ids = distinct_ids(self.edges[at] for at in self.alone)
        self.alone_edges: dict[int, Edge] = dict(zip(ids, ctx.native.native.core.get(ids), strict=True))

    def judgment(self, at: int) -> Judgment:
        return self.judgments[self.judgment_at[at]]

    def text(self, place: int) -> str | None:
        return None if place == self.no_place else self.texts[place]

    def seen(self, at: int, edge: Edge) -> Seen:
        """What row `at` names, `edge` being its edge: what the rule words its finding or
        incomplete item from."""
        src = Endpoint(self.src(at), self.text(self.src_symbol_at[at]))
        unresolved = self.judgment(at) is Judgment.UNRESOLVED
        dst = Endpoint(self.dst(at), self.text(self.dst_symbol_at[at]), unresolved=unresolved)
        return Seen(
            edge,
            src,
            dst,
            self.texts[self.label_at[at]],
            self.texts[self.unknown_at[at]],
            tuple(self.identities[self.identity_at[at]]),
            self.offer(at),
        )

    def edge_rows(self) -> RowEdges:
        """The edges of the rows the rule takes as findings."""
        if self.row_edges is None:
            alone = self.alone_set
            ids = distinct_ids(edge for row, edge in enumerate(self.edges) if row not in alone)
            self.row_edges = RowEdges(self.ctx.native.native.core, ids)
        return self.row_edges

    def prepare_output(self, image: RuleImage) -> tuple[bytes, bytes]:
        """Rebind raw witnesses by value. Row order and handles can both shift.

        Keep a byte slice per distinct witness. Only the complete legacy
        summary needs the expanded clean payloads.
        """
        rows = self.edge_rows()
        link = rows.core.link
        keys: bytes = link.witness_keys(rows.ids.tobytes())
        self.render_keys = {edge: keys[i * 33 : i * 33 + 32] for i, edge in enumerate(rows.ids)}
        before = image.page(0)
        data = image.page(1)
        if not data or before != keys:
            old = (
                {}
                if not before or not data
                else dict(zip((before[i : i + 33] for i in range(0, len(before), 33)), data.split(b"\n"), strict=True))
            )
            current = [keys[i : i + 33] for i in range(0, len(keys), 33)]
            missing = [i for i, k in enumerate(current) if k not in old]
            ids = array("I", (rows.ids[i] for i in missing))
            for i, value in zip(missing, link.witness_rows(ids.tobytes()), strict=True):
                old[current[i]] = orjson.dumps(value)
            data = b"\n".join(old[k] for k in current)
            image.save_from([(0, keys), (1, data)])
        rows.encoded = data
        if image.verify and orjson.dumps(list(rows.witness_rows().values())) != orjson.dumps(
            link.witness_rows(rows.ids.tobytes())
        ):
            raise AssertionError("output witness rebound to a different edge")
        scopes = dict(zip(rows.ids, keys[32::33], strict=True))
        # Edge ids move. Bind the source's row order to the ordered
        # distinct witnesses by local position, including repetitions.
        rank = {edge: i for i, edge in enumerate(rows.ids)}
        stamp = sha256(keys)
        stamp.update(array("I", (rank.get(edge, self.no_place) for edge in self.edges)).tobytes())
        return bytes(scopes.get(edge, 0) for edge in self.edges), stamp.digest()

    def presentation(self, at: int) -> bytes:
        # Worded reads Seen and the judgment. The witness digest
        # includes current coordinates, surface, kind and refined attrs.
        return self.render_keys[self.edges[at]] + orjson.dumps(
            (
                self.rule.spec.primitive,
                self.src(at),
                self.text(self.src_symbol_at[at]),
                self.dst(at),
                self.text(self.dst_symbol_at[at]),
                self.texts[self.label_at[at]],
                self.texts[self.unknown_at[at]],
                self.offer(at),
                self.judgment(at),
            )
        )

    def handle(self, at: int) -> EdgeHandle:
        return EdgeHandle(self.edge_rows(), self.edges[at])

    def witnesses(self, at: int) -> tuple[Edge, ...]:
        return (self.handle(at).get(),)

    def witness_ids(self, at: int) -> tuple[int, ...]:
        return (self.edges[at],)

    def offer(self, at: int) -> str:
        """The export name that hands row `at`'s origin to its source; empty for none."""
        return self.text(self.offer_at[at]) or ""

    def origin(self, at: int) -> str:
        """The dotted names row `at`'s edge resolves to, joined by commas; empty for none."""
        return self.text(self.origin_at[at]) or ""

    def src(self, at: int) -> str:
        return self.modules[self.src_at[at]]

    def dst(self, at: int) -> str | None:
        place = self.dst_at[at]
        return None if place == self.no_place else self.modules[place]

    def subjects(self, at: int) -> tuple[str, ...]:
        return subjects_of(self.src(at), self.dst(at))

    def parts(self, ats: Sequence[int]) -> tuple[list[tuple[WitnessRow, ...]], list[str], list[tuple[str, ...]]]:
        """The witness rows, owner module and subjects of rows `ats`: the witness rows from the
        link in one call, owners and subjects once per module and pair of modules."""
        if not ats:
            return [], [], []
        by_edge, edges = self.edge_rows().witness_rows(), self.edges
        witnesses: list[tuple[WitnessRow, ...]] = [(by_edge[edges[at]],) for at in ats]
        owners = [owner_module(self.ctx.owner(module)) for module in self.modules]
        src_at, dst_at = self.src_at, self.dst_at
        subjects_by_pair: dict[tuple[int, int], tuple[str, ...]] = {}
        subjects = []
        for at in ats:
            pair = (src_at[at], dst_at[at])
            found = subjects_by_pair.get(pair)
            if found is None:
                found = subjects_by_pair[pair] = self.subjects(at)
            subjects.append(found)
        return witnesses, [owners[src_at[at]] for at in ats], subjects

    def finding(self, at: int, identity: tuple[str, ...]) -> Finding:
        handle = self.handle(at)
        return Finding(
            rule=self.rule.spec.id,
            identity=identity,
            detail=Worded(self, at),
            owner=self.ctx.owner(self.src(at)),
            subjects=self.subjects(at),
            ledgerable=bool(self.ledgerable[at]),
            unknown=bool(self.unknown[at]),
            witness=handle,
        )


class NativeRuleContext(RuleContext):
    """RuleContext over a NativeGraphIndex: the evaluator judges, selects and searches; Python
    makes findings and messages."""

    def __init__(self, config: Config, graph: Graph, labeler: NativeLabeler, inputs: RuleInputs) -> None:
        super().__init__(config, graph, labeler, inputs)
        index = labeler.index
        assert isinstance(index, NativeGraphIndex)
        self.native = index
        self.initial_reads = index.native.link.consumer_reads()
        self.owners: dict[str, Owners | None] = {}
        # What `prepare` judged in one pass, until `judged` and `coverage_required` take it: a
        # value of this run, never of the evaluator.
        self.prepared: Any = None
        self.verify = False
        labeler.read_from(self)

    @cached_property
    def plan(self) -> RulePlan:
        rules = [primitive_of(spec)(self, spec) for spec in self.config.rules.values()]
        return RulePlan(self.config, self.native.native, self.labeler.providers, rules)

    @cached_property
    def evaluator(self) -> Any:
        """The native evaluator of this run: labels, and every edge rule compiled. The rules read
        the link only: it is frozen first, if the graph source did not freeze it once the last
        pack output was applied (D253)."""
        native: Any = import_module()
        link = self.native.native.link
        if not link.frozen:
            link.freeze()
        with engine_errors():
            text = self.plan.text(lambda plan: native.Rules.reads(link, plan))
            images = self.inputs.images
            if images is None:
                self.rule_policy = self.edge_policy = b""
                return native.Rules(link, text)
            self.rule_policy, self.edge_policy = policy(text)
            paths = RuleImage(self.edge_policy, [-4], images)
            journal = RuleImage(self.edge_policy, [-6], images)
            delta = self.inputs.delta
            providers_changed = delta is not None and journal.page(10) != self.rule_policy
            evaluator = native.Rules(link, text, delta, paths.read(), journal.page, providers_changed)

            data, n, total = evaluator.path_cache()
            paths.publish(data)
            count("rule_paths_decoded", evaluator.paths_decoded())
            count("rule_global_rebuilds", int(n > 0 and n == total))
            offers = RuleImage(self.rule_policy, [-5], images)
            previous = journal.page(9) if delta else offers.read()
            data, n, total = evaluator.offer_cache(previous or b"")
            if delta:
                journal.save_from([(9, data), (10, self.rule_policy)])
            else:
                offers.publish(data)
            count("rule_global_rebuilds", int(n > 0 and n == total))
            if delta:
                evaluator.emit(journal.page)
                journal.save_from(evaluator.contributions())
                full, scanned, pages = evaluator.writer_counts()
                count("rule_core_stamps", evaluator.core_stamps())
                count("rule_writer_pages", pages)
                count("rule_writer_full", int(full))
                count("rule_writers_scanned", scanned)
                rebuilt = evaluator.production_rebuilt()
                count("rule_label_build_all", int(rebuilt))
            if paths.verify:
                self.cold = native.Rules(link, text)
                if self.cold.conflicts() != evaluator.conflicts():
                    raise AssertionError("restored label conflicts differ")
            return evaluator

    def run_rule(self, call: Callable[..., tuple[T, Any]], rule: RuleType, *args: Any) -> T:
        """`call`, one of the evaluator's calls on one rule, on `rule`'s place in the plan, with
        the labels set two ways that it met recorded (`NativeLabeler.ask`)."""
        return self.labeler.ask(call, self.plan.index[rule.spec.id], *args)

    def changed_keys(self) -> list[str]:
        keys = []
        for key, before, after in self.evaluator.changes():
            if before != after:
                keys.append(key)
                count("rule_key_changes." + key[0], 1)
        return keys

    def prepare(self, specs: list[RuleSpec]) -> None:
        """The evaluator judges every rule over edges among `specs` in one pass over the edges;
        this run holds the rows until each rule asks for them (`judged`)."""
        index = self.plan.index
        evaluator = self.evaluator
        rules = [index[spec.id] for spec in specs]
        # Folded imports have their own row layout.
        image = RuleImage(self.edge_policy + b"/folded-imports", rules, self.inputs.images)
        if self.inputs.delta:
            evaluator.subscribe(self.changed_keys())
        self.prepared = self.labeler.ask(evaluator.prepare, rules, image.read(), image.page)
        if image.verify:
            truth, _ = self.cold.prepare(rules)
            if not self.prepared.same(truth):
                raise AssertionError("restored rule rows, covers or conflicts differ")
        count("rule_label_key_hits", self.prepared.label_hits())
        count("rule_selected_shards_opened", evaluator.symbol_counts()[1])
        _, scanned, _ = self.prepared.address_stats()
        count("relation_row_scan", scanned)
        count("rule_full_selection", int(self.prepared.full()))
        count("rule_global_comparisons", self.prepared.visited() if self.prepared.full() else 0)
        count("rule_sources_visited", self.prepared.visited())
        count("restored_rule_edges", self.prepared.restored())
        for name, n in self.prepared.counts():
            count("judged." + name, n)
        self.verify = image.verify
        updates, hits = self.prepared.walks()
        sources = self.prepared.walk_inputs()
        count("walk_source_names", sources)
        count("walk_updates", updates)
        count("walk_restored", hits)
        image.save(self.prepared)
        count("edges_judged", self.prepared.edges_judged())

    def record_rule_reads(self) -> None:
        # The assembly sweep precedes the evaluator. Account for it separately.
        before = self.initial_reads
        after = self.native.native.link.consumer_reads()
        count("rule_column_reads", after[0] - before[0] + after[3] - before[3])

    def find_conflicts(self) -> None:
        """The evaluator labels every module before any rule runs and finds each label set two
        ways, with the sources of each (D44, D168)."""
        with engine_errors():
            conflicts = self.evaluator.conflicts()
        total, opened = self.evaluator.symbol_counts()
        count("rule_symbol_shards", total)
        count("rule_label_shards_opened", opened)
        self.labeler.word(conflicts)

    @staticmethod
    def alone_reports(rule: EdgeRule, rows: JudgedRows) -> Iterator[tuple[int, RuleRun]]:
        """Each row whose judgment the rule does not take as a finding, with what the rule's
        `report` words of it."""
        for at in rows.alone:
            seen = rows.seen(at, rows.alone_edges[rows.edges[at]])
            yield at, rule.worded(seen, rows.judgment(at))

    def judged(self, rule: EdgeRule) -> None:
        """The evaluator's rows of an edge, entrypoint, signature or use-shape rule, into the
        rule's findings table in the order the rule judges: a violation (or a slot of unknown
        type the rule reports as a finding) is a row of the evaluator's columns, and a row the
        rule's `report` words is a row it made."""
        rows = JudgedRows(self, rule, self.run_rule(self.evaluator.judge, rule, self.prepared))
        table = rule.run.findings
        number = table.take(rows)
        start = 0
        for at, reported in self.alone_reports(rule, rows):
            table.add_rows(number, start, at)
            table.extend(reported.findings)
            rule.run.incomplete.extend(reported.incomplete)
            start = at + 1
        table.add_rows(number, start, len(rows.edges))

    def export_run(self, rule: ExportPrimitive) -> RuleRun:
        """The evaluator's check of an export rule, its rows made into findings and incomplete
        items in order; a witness edge is kept as a handle."""
        # One ordered walk is cheaper than verifying every symbol and
        # replaying compiled visits. The shared visited set owns first trails.
        count("export_fresh_walks")
        rows = self.run_rule(self.evaluator.export, rule)
        core = self.native.native.core
        edges = RowEdges(core, distinct_ids(row[5] for row in rows if row[5] is not None))
        spec = rule.spec
        run = rule.run
        for what, name, module, label, trail, edge_id, ledgerable, unknown, identity, subject in rows:
            if what == "unknown":
                run.incomplete.append(rule.unknown_item(spec.id, module, name, trail, label, subject))
                continue
            if what == "unresolved":
                run.incomplete.append(rule.unresolved_item(spec.id, module, name))
                continue
            message = rule.message(module, trail, label)
            handle = EdgeHandle(edges, edge_id) if edge_id is not None else None
            detail: Shown = RowDetail(message, handle) if handle is not None else FindingDetail(message, None)
            finding = Finding(
                rule=spec.id,
                identity=tuple(identity),
                detail=detail,
                owner=self.owner(module),
                subjects=(module, subject),
                ledgerable=ledgerable,
                unknown=unknown,
                witness=handle,
            )
            run.findings.append(finding)
        return run

    def inventory_judged(self, rule: EdgeInventory) -> None:
        """The evaluator's rows of an inventory over edges: the first destination with each
        identity, kept as a handle, and the ones it cannot place, which the rule reports itself;
        then the classification file's entries, as `EdgeInventory.evaluate` compares them."""
        rows = JudgedRows(self, rule, self.run_rule(self.evaluator.judge, rule, self.prepared))
        for _, reported in self.alone_reports(rule, rows):
            rule.run.findings.extend(reported.findings)
            rule.run.incomplete.extend(reported.incomplete)
        alone = rows.alone_set
        seen: dict[tuple[str, ...], tuple[EdgeHandle, str, str | None]] = {}
        for at in range(len(rows.edges)):
            if at not in alone:
                seen[rows.identities[rows.identity_at[at]]] = (rows.handle(at), rows.src(at), rows.dst(at))
        spec = rule.spec
        classified = rule.classifications()
        for identity in sorted(seen):
            if identity in classified:
                continue
            handle, src, dst = seen[identity]
            finding = Finding(
                rule=spec.id,
                identity=identity,
                detail=RowDetail(rule.unclassified(identity), handle),
                owner=self.owner(src),
                subjects=subjects_of(src, dst),
                witness=handle,
            )
            rule.run.findings.append(finding)
        for identity in sorted(classified - set(seen)):
            rule.run.findings.append(self.finding(spec, identity, rule.stale(identity), None, ledgerable=False))

    def entity_rows(self, rule: EntityRule) -> list[tuple[str, str, str | None, int, list[str]]]:
        evaluator = self.evaluator
        index = self.plan.index[rule.spec.id]
        store = RuleImage(self.rule_policy, [-1, index], self.inputs.images)
        previous = store.read()
        if previous is None:
            return self.run_rule(evaluator.entities, rule)
        rows, data, judged, reused = self.run_rule(evaluator.entity_delta, rule, previous)
        count("entities_judged", judged)
        count("entities_reused", reused)
        if store.verify and rows != self.run_rule(evaluator.entities, rule):
            raise AssertionError("restored entities differ")
        store.publish(data)
        return rows

    def layout_roots(self, within: str) -> list[str]:
        with engine_errors():
            return self.evaluator.layout_roots(within)

    def defined_in(self, paths: list[str]) -> list[list[str] | None]:
        with engine_errors():
            return self.evaluator.defined_in(paths)

    def registry_modules(self, pattern: str) -> list[tuple[str, str]]:
        with engine_errors():
            return self.evaluator.registry_modules(pattern)

    def coverage_required(self, rule: CoveragePrimitive) -> dict[str, tuple[CoverSpec, str | None]]:
        """The evaluator's paths of a coverage rule, from the witness ids of the findings its rule
        covers name, each with the first cover that needs it; what it cannot tell goes to the
        rule's run. The rule's class words both."""
        witnesses: list[bytes | None] = []
        for cover in rule.spec.covers:
            run = self.results.get(cover.rule) if cover.rule else None
            if run is None:
                witnesses.append(None)
                continue
            witnesses.append(run.findings.witness_ids().tobytes())
        paths, incomplete = self.relation(self.evaluator.coverage, rule, witnesses)
        covers = rule.spec.covers
        for what, at, module, surface in incomplete:
            if what == "not-run":
                rule.not_run(covers[at])
            elif what == "unknown-selection":
                rule.unknown_selection(module, covers[at])
            elif what == "unread-items":
                rule.unread_items(module, surface)
            elif what == "unread-bound":
                rule.unread_items(module, surface, "it is bound more than once")
            elif what == "unread-rebound":
                rule.unread_items(module, surface, "it is bound again by a form the reading cannot read")
            elif what == "unread-lazy":
                rule.unread_items(module, surface, "the module does not bind it, and its `__getattr__` may serve it")
            elif what == "unread-core-items":
                rule.unread_core_items(surface)
            elif what == "computed-load":
                rule.computed_load(module, surface)
            else:
                rule.unplaced(module, surface)
        return {path: (covers[at], module) for path, at, module in paths}

    def owner(self, module: str | None) -> Owners | None:
        """A finding's owners, one lookup per module: the evaluator's rows name few modules many
        times."""
        if module is None:
            return None
        found = self.owners.get(module)
        if found is None:
            found = self.owners[module] = super().owner(module)
        return found

    def relation(self, call: Callable[..., tuple[T, Any]], rule: RuleType, *args: Any) -> T:
        if self.prepared is None:
            return self.folded(call, rule, *args)
        store = RuleImage(self.rule_policy, [-2, self.plan.index[rule.spec.id]], self.inputs.images)
        data = store.read()
        if data is None:
            return self.folded(call, rule, *args)
        self.prepared.feed(data)
        result = self.folded(call, rule, *args)
        state, hits, changed = self.prepared.refreshed()
        store.publish(state)
        count(getattr(call, "__name__", "relation") + "_hits", hits)
        count(getattr(call, "__name__", "relation") + "_updates", changed)
        return result

    def folded(self, call: Callable[..., tuple[T, Any]], rule: RuleType, *args: Any) -> T:
        result = self.run_rule(call, rule, *args, self.prepared)
        if self.verify:
            truth, _ = call(self.plan.index[rule.spec.id], *args)
            if result != truth:
                raise AssertionError(f"compact relation differs for {rule.spec.id}")
        return result

    def cycle_rows(self, rule: CyclePrimitive) -> list[CycleRow]:
        rows = self.folded(self.evaluator.pairs, rule)
        with engine_errors():
            return [CycleRow(edge, target, Judgment(name), *rest) for edge, target, name, *rest in rows]

    def cycle_identities(self, rule: CyclePrimitive, steps: list[tuple[int, int]]) -> list[tuple[str, ...]]:
        found = self.run_rule(self.evaluator.cycle_identities, rule, steps)
        return [tuple(identity) for identity in found]

    def reach_found(self, rule: ReachPrimitive) -> list[Found]:
        """The evaluator's search of a reach rule, its paths made into Edges."""
        found = self.folded(self.evaluator.reach, rule)
        with engine_errors():
            verdicts = [Truth(verdict) if verdict is not None else None for _, _, _, verdict, _ in found]
        ids = distinct_ids(edge for _, _, path, _, _ in found for edge, _ in path)
        edges = dict(zip(ids, self.native.native.core.get(ids), strict=True))
        out = []
        for (what, source, path, _, named), verdict in zip(found, verdicts, strict=True):
            walked = tuple(edges[edge] for edge, _ in path)
            seen = named_seen(walked[-1], source, named, what == "unresolved") if walked else None
            out.append(Found(what, source, walked, seen, verdict))
        return out


class ScopedRuleContext(NativeRuleContext):
    """The rule context of a scoped run (`EngineScope`): the evaluator labels only the modules the
    scope's edges read and judges only the edges of its source modules (`Rules.focused`), with no
    stored rule image. Everything that words and keeps rows is `NativeRuleContext`'s."""

    def __init__(
        self, config: Config, graph: Graph, labeler: NativeLabeler, inputs: RuleInputs, scope: EngineScope
    ) -> None:
        self.scope = scope
        super().__init__(config, graph, labeler, inputs)

    @cached_property
    def modules(self) -> list[str]:
        """The modules the evaluator labels, in graph order (`Rules.focus_modules`)."""
        native: Any = import_module()
        with engine_errors():
            found: list[str] = native.Rules.focus_modules(self.native.native.link, sorted(self.scope.sources))
        return found

    @cached_property
    def plan(self) -> RulePlan:
        rules = [primitive_of(spec)(self, spec) for spec in self.config.rules.values()]
        return RulePlan(self.config, self.native.native, self.labeler.providers, rules, focus=self.modules)

    @cached_property
    def evaluator(self) -> Any:
        native: Any = import_module()
        link = self.native.native.link
        if not link.frozen:
            link.freeze()
        with engine_errors():
            text = self.plan.text(lambda plan: native.Rules.reads(link, plan))
            self.rule_policy, self.edge_policy = policy(text)
            # The link holds the index's symbol page when the check opened it (`focus_symbols`).
            evaluator = native.Rules.focused(link, text, self.modules, sorted(self.scope.sources), self.scope.trace)
        # The evaluator's value columns hold the scope's modules only, in this order.
        self.labeler.module_ordinal = {module: at for at, module in enumerate(self.modules)}
        self.labeler.value_columns = {}
        return evaluator

    def prepare(self, specs: list[RuleSpec]) -> None:
        index = self.plan.index
        self.prepared = self.labeler.ask(self.evaluator.prepare, [index[spec.id] for spec in specs])
        self.verify = False

    def counters(self) -> tuple[int, int]:
        """(modules labelled, edges judged) of the run."""
        if self.prepared is None:
            return 0, 0
        return len(self.modules), self.prepared.edges_judged()


class NativeGraphIndex(GraphIndex):
    """GraphIndex over a NativeGraph: nothing reads every edge unless a caller asks for it."""

    def __init__(self, graph: NativeGraph) -> None:
        self.graph = graph
        self.native = graph
        self.core_count: int = graph.link.core_count()
        self.module_order: dict[str, list[str]] = {}
        self.facts = NativeSymbolFacts(graph)
        self.path_to_module = {path: module for module, path in graph.modules.items()}
        self.module_of_symbol = Memo(self.find_module)

    context_class: type[RuleContext] = NativeRuleContext
    scoped_context_class: type[RuleContext] = ScopedRuleContext
    labeler_class: type[NativeLabeler] = NativeLabeler

    def modules_of(self, kind: str) -> list[str]:
        """Source modules of `kind` in the order their first edge appears."""
        found = self.module_order.get(kind)
        if found is None:
            found = self.module_order[kind] = self.native.link.source_modules(kind)
        return found

    def module_edges(self, kind: str, module: str) -> list[Edge]:
        """One module's edges of one kind, core then pack, with no irregular edges sorted out."""
        return self.native.core.get(array("I", self.native.link.ids_from(kind, module)))

    @cached_property
    def ordinals(self) -> dict[int, int]:  # type: ignore[override]
        """Each edge's place among edges with the same module, scope, kind and surface. Reads
        every edge: only explain asks for it."""
        out = self.count_ordinals()
        for row, last in self.native.repeats.items():
            out[row] = out[last]
        return out

    @cached_property
    def module_imports(self) -> Mapping[str, list[Edge]]:  # type: ignore[override]
        """Module-scope import edges per module."""

        def imports(module: str) -> list[Edge]:
            return [e for e in self.module_edges("import", module) if e.site.scope in (MODULE_SCOPE, "")]

        return LazyModules(self.modules_of("import"), imports)

    @cached_property
    def module_rebinds(self) -> Mapping[str, list[Edge]]:  # type: ignore[override]
        """`rebind` edges per module: the names an export module hands out by assigning them again."""
        return LazyModules(self.modules_of("rebind"), lambda module: self.module_edges("rebind", module))

    def edges_at(self, handles: list[int]) -> list[Edge]:
        return self.native.core.get(array("I", handles))
