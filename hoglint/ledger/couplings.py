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
from hoglint.native.bridge import engine_errors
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
        config = self.result.config
        edges = [edge for edge in self.graph.edges if self.touches(edge)]
        ids = [edge.handle for edge in edges]
        out: Counter[Coupling] = Counter()
        for at, spec in enumerate(config.rules.values()):
            if not spec.ledger:
                continue
            columns = edge_columns(spec.identity)
            primitive = primitive_of(spec)
            if issubclass(primitive, CyclePrimitive):
                out.update(self.reported_couplings(at, spec, edges, ids))
            elif issubclass(primitive, EdgeRule):
                paths = [column.split(".") for column in columns]
                with engine_errors():
                    found = self.evaluator().edge_values(at, ids, paths)
                for edge, values in zip(edges, found, strict=True):
                    if values is not None:
                        out.update(self.couplings(spec.id, edge, {tuple(value) for value in values}))
            elif not columns:
                kinds = set(rule_kinds(spec, config.views))
                for edge in edges:
                    if not kinds or edge.kind in kinds:
                        out.update(self.couplings(spec.id, edge, {()}))
        return dict(out)

    def pair(self, modules: tuple[str, ...], group: str) -> tuple[str | None, ...]:
        """The groups of a source and a destination module; None for a group that is not known."""
        if group == "module":
            return modules
        return tuple(self.result.labeler.known_text(module, group) for module in modules)

    def reported_couplings(self, at: int, spec: RuleSpec, edges: list[Edge], ids: list[int]) -> list[Coupling]:
        """A cycle rule's couplings: each edge it sees, to each destination whose pair of groups is the
        pair of one of its rows, with the rule's `edge.*` identity values as an edge rule's carry."""
        group = CyclePrimitive.group_of(self.result.config, spec)
        run = self.result.runs.get(spec.id)
        if run is None:
            return []
        table = run.findings
        pairs = {self.pair(table.subjects(row), group) for row in range(len(table))}
        if not pairs:
            return []
        paths = [column.split(".") for column in edge_columns(spec.identity)]
        with engine_errors():
            found = self.evaluator().edge_values(at, ids, paths)
        out: list[Coupling] = []
        for edge, values in zip(edges, found, strict=True):
            if values is None:
                continue
            src = edge.site.module
            reported = [target for target in edge.targets if self.pair((src, target.module), group) in pairs]
            columns = {tuple(value) for value in values}
            out.extend((spec.id, src, str(target), edge.kind, value) for target in reported for value in columns)
        return out

    def evaluator(self) -> Any:
        """The run's native evaluator, which judges which edges a rule sees and their columns."""
        labeler = self.result.labeler
        if not isinstance(labeler, NativeLabeler) or labeler.evaluator is None:
            raise EngineError("the couplings scan needs a run of the native evaluator")
        return labeler.evaluator

    @staticmethod
    def couplings(rule: str, edge: Edge, values: Iterable[tuple[str, ...]]) -> list[Coupling]:
        return [(rule, edge.site.module, dst, edge.kind, value) for dst in destinations(edge) for value in values]

    def witnesses(self) -> dict[LineKey, list[Coupling]]:
        """The couplings behind each ledgerable finding that has a witness in scope."""
        if not self.scope:
            return {}
        rules = self.result.config.rules
        out: dict[LineKey, list[Coupling]] = {}
        for rule, run in self.result.runs.items():
            spec = rules.get(rule)
            if spec is None or not spec.ledger:
                continue
            table = run.findings
            positions = [i for i, column in enumerate(spec.identity) if column.startswith(EDGE_ROOT)]
            for row in range(len(table)):
                if not table.counts(row):
                    continue
                witnesses = table.witnesses(row)
                if not any(self.touches(edge) for edge in witnesses):
                    continue
                identity = table.identity(row)
                values = tuple(identity[i] for i in positions if i < len(identity))
                for edge in witnesses:
                    out.setdefault((rule, identity), []).extend(self.couplings(rule, edge, (values,)))
        return out
