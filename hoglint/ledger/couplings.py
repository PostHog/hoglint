"""Couplings: the evidence move admission reads, cut to the modules a rename touches.

A coupling is (rule, src module, dst, edge kind, values). `values` are the rule's `edge.*`
identity columns for that edge, for example a use's shape label. They carry what the rule judges
besides the two ends, so a move that also changes how code uses a symbol finds no old coupling
to admit it. A rule whose identity names `edge.*` columns but whose primitive does not judge single
edges counts no coupling, so its growth is never admitted as a move.

A cycle rule counts only the edges of the pairs its rows report (D151). The edges between two groups
are no debt until they close a cycle, so a move that makes a new cycle out of edges no row reported
at the base is code growth. A rename of a group on a reported cycle keeps its edges, and is admitted.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from typing import Any

from hoglint.config.model import RuleSpec
from hoglint.ledger.envelope import EngineError
from hoglint.ledger.file import LineKey
from hoglint.model import Edge, Graph
from hoglint.native.graph import NativeGraph
from hoglint.native.labels import NativeLabeler
from hoglint.rules.base import EdgeRule, rule_kinds
from hoglint.rules.engine import RunResult, primitive_of
from hoglint.rules.graphs import CyclePrimitive

Coupling = tuple[str, str, str, str, tuple[str, ...]]  # (rule, src module, dst, edge kind, edge columns)
EDGE_ROOT = "edge."


def edge_columns(identity: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(column for column in identity if column.startswith(EDGE_ROOT))


def destinations(edge: Edge) -> list[str]:
    return [str(target) for target in edge.targets] or [edge.surface]


class CouplingScan:
    """Counts couplings and lists finding witnesses for the edges whose source module or target
    module is in `scope`. An empty scope counts nothing."""

    def __init__(self, result: RunResult, graph: Graph, scope: frozenset[str]) -> None:
        self.result = result
        self.graph = graph
        self.scope = scope

    def touches(self, edge: Edge) -> bool:
        return edge.site.module in self.scope or any(target.module in self.scope for target in edge.targets)

    def counts(self) -> dict[Coupling, int]:
        if not self.scope:
            return {}
        if isinstance(self.graph, NativeGraph):
            ids = self.graph.link.scoped_edges(sorted(self.scope))
            edges = self.graph.core.get(ids)
        else:
            edges = [edge for edge in self.graph.edges if self.touches(edge)]
        out: Counter[Coupling] = Counter()
        for at, spec in enumerate(self.result.config.rules.values()):
            if not spec.ledger:
                continue
            for couplings in self.edge_couplings(at, spec, edges):
                out.update(couplings)
        return dict(out)

    def edge_couplings(self, at: int, spec: RuleSpec, edges: list[Edge]) -> list[list[Coupling]]:
        """Per edge of `edges`, the couplings of rule `spec` (the `at`-th rule) behind it, each with
        the edge's own `edge.*` identity values. `counts` sums them and `witnesses` lists them per
        row, so a witness is looked up under a key the scan counted."""
        columns = edge_columns(spec.identity)
        primitive = primitive_of(spec)
        if issubclass(primitive, CyclePrimitive):
            return self.reported_couplings(at, spec, edges)
        if issubclass(primitive, EdgeRule):
            found = self.edge_values(at, edges, columns)
            return [
                [] if values is None else self.couplings(spec.id, edge, {tuple(value) for value in values})
                for edge, values in zip(edges, found, strict=True)
            ]
        if columns:
            return [[] for _ in edges]
        kinds = set(rule_kinds(spec, self.result.config.views))
        return [self.couplings(spec.id, edge, {()}) if not kinds or edge.kind in kinds else [] for edge in edges]

    def edge_values(self, at: int, edges: list[Edge], columns: tuple[str, ...]) -> list[Any]:
        """The values of `columns` per destination of each edge rule `at` sees; None for an edge it
        does not see."""
        paths = [column.split(".") for column in columns]
        labeler = self.native_labeler()
        return labeler.ask(labeler.answers().edge_values, at, [edge.handle for edge in edges], paths)

    def pair(self, modules: tuple[str, ...], group: str) -> tuple[str | None, ...]:
        """The groups of a source and a destination module; None for a group that is not known."""
        if group == "module":
            return modules
        return tuple(self.result.labeler.known_text(module, group) for module in modules)

    def reported_couplings(self, at: int, spec: RuleSpec, edges: list[Edge]) -> list[list[Coupling]]:
        """A cycle rule's couplings per edge: to each destination whose pair of groups is the pair
        of one of its rows, with the rule's `edge.*` identity values as an edge rule's carry."""
        group = CyclePrimitive.group_of(self.result.config, spec)
        run = self.result.runs.get(spec.id)
        if run is None:
            return [[] for _ in edges]
        table = run.findings
        pairs = {self.pair(table.subjects(row), group) for row in range(len(table))}
        if not pairs:
            return [[] for _ in edges]
        found = self.edge_values(at, edges, edge_columns(spec.identity))
        out: list[list[Coupling]] = []
        for edge, values in zip(edges, found, strict=True):
            if values is None:
                out.append([])
                continue
            src = edge.site.module
            reported = [target for target in edge.targets if self.pair((src, target.module), group) in pairs]
            columns = {tuple(value) for value in values}
            out.append([(spec.id, src, str(target), edge.kind, value) for target in reported for value in columns])
        return out

    def native_labeler(self) -> NativeLabeler:
        """The run's labeler, whose native evaluator judges which edges a rule sees and their
        columns."""
        labeler = self.result.labeler
        if not isinstance(labeler, NativeLabeler) or labeler.context is None:
            raise EngineError("the couplings scan needs a run of the native evaluator")
        return labeler

    @staticmethod
    def couplings(rule: str, edge: Edge, values: Iterable[tuple[str, ...]]) -> list[Coupling]:
        return [(rule, edge.site.module, dst, edge.kind, value) for dst in destinations(edge) for value in values]

    def witnesses(self) -> dict[LineKey, list[Coupling]]:
        """The couplings behind each ledgerable finding that has a witness in scope. A finding with a
        witness that carries no coupling of its rule gets none, so its line is never admitted."""
        if not self.scope:
            return {}
        out: dict[LineKey, list[Coupling]] = {}
        for at, spec in enumerate(self.result.config.rules.values()):
            run = self.result.runs.get(spec.id)
            if run is None or not spec.ledger:
                continue
            table = run.findings
            rows: dict[int, tuple[Edge, ...]] = {}
            for row in range(len(table)):
                witnesses = table.witnesses(row) if table.counts(row) else ()
                if any(self.touches(edge) for edge in witnesses):
                    rows[row] = witnesses
            if not rows:
                continue
            edges = list({edge.handle: edge for witnesses in rows.values() for edge in witnesses}.values())
            by_edge = dict(zip((edge.handle for edge in edges), self.edge_couplings(at, spec, edges), strict=True))
            unjudged: set[LineKey] = set()
            for row, witnesses in rows.items():
                key = (spec.id, table.identity(row))
                for edge in witnesses:
                    if not by_edge[edge.handle]:
                        unjudged.add(key)
                    out.setdefault(key, []).extend(by_edge[edge.handle])
            for key in unjudged:
                out[key] = []
        return out
