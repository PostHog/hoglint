"""The rules read the link only (D253): it is frozen once the last pack output is applied, and
nothing writes an edge, a refinement or a symbol fact into it after."""

from __future__ import annotations

from pathlib import Path

import pytest

from hoglint.model import Edge, Resolution
from hoglint.native.bridge import import_module
from hoglint.native.graph import NativeGraph, NativeSink
from hoglint.native.rules import NativeRuleContext
from hoglint.packs.django.shapes import VOCABULARY
from hoglint.plugins import Refinements

from rules.engines import engine_of
from rules.support import GraphBuilder, config_from, native_graph

CROSS = """
schema = 1

[fields]
package = { type = "id" }

[[assign]]
match = "products/{product}/**"
set = { package = "{product}" }

[[assign]]
match = "core/**"
set = { package = "core" }

[rules.cross]
primitive = "edge"
kinds = ["import"]
select = "src.package != dst.package"
identity = ["src.module", "dst.module"]
growth_key = ["src.module"]
"""


def cross_graph() -> NativeGraph:
    """One import across packages."""
    return native_graph(
        GraphBuilder()
        .module("core.a", "products.billing.logic")
        .edge("import", "core.a", "products.billing.logic")
        .graph
    )


def judged(tmp_path: Path, graph: NativeGraph) -> NativeGraph:
    """`graph` once the rules judged it."""
    result = engine_of(config_from(tmp_path, CROSS), graph, tmp_path).evaluate()
    assert len(result.findings()) == 1
    return graph


def judged_graph(tmp_path: Path) -> NativeGraph:
    """A graph the rules judged: one import across packages."""
    return judged(tmp_path, cross_graph())


def test_the_rules_freeze_the_link_they_read(tmp_path: Path) -> None:
    assert judged_graph(tmp_path).link.frozen


def test_a_frozen_link_refuses_every_write(tmp_path: Path) -> None:
    graph = cross_graph()
    # A staged batch made before the freeze (empty: applying it is a write all the same).
    staged = graph.link.django_uses([], [], VOCABULARY)
    judged(tmp_path, graph)
    sink = NativeSink(graph)
    symbols = dict(graph.symbols)
    edge = graph.edges[0]
    added = Edge(
        kind="import",
        site=edge.site,
        surface=edge.surface,
        targets=edge.targets,
        resolution=Resolution.RESOLVED,
        contexts=edge.contexts,
        producer="late@1",
    )
    refinements = Refinements()
    refinements.add(edge.handle, "late")
    writes = [
        lambda: sink.add_edges("late@1", [added], "test"),
        lambda: sink.refine("late@1", frozenset({"import"}), refinements),
        lambda: graph.link.refine_staged("late@1", staged),
        lambda: sink.add_symbols({"core.a.late": {"kind": "function"}}),
        lambda: graph.link.release_kinds([]),
        graph.link.release_facts,
    ]
    for write in writes:
        with pytest.raises(ValueError, match="the link is frozen for the rules"):
            write()
    assert len(graph.edges) == 1
    assert graph.edges[0].shape == edge.shape
    assert dict(graph.symbols) == symbols


def test_the_rules_refuse_a_link_that_is_not_frozen() -> None:
    graph = native_graph(GraphBuilder().module("core.a").graph)
    native = import_module()
    with pytest.raises(ValueError, match="rules read a frozen link"):
        native.Rules(graph.link, "{}")


def test_lookups_on_a_frozen_link_add_no_name_and_find_nothing_unknown(tmp_path: Path) -> None:
    """A lookup of a name the link lacks gives an empty answer and interns nothing: the rules
    made over the frozen link still read it."""
    graph = cross_graph()
    ctx = engine_of(config_from(tmp_path, CROSS), graph, tmp_path).rule_context()
    assert isinstance(ctx, NativeRuleContext)
    evaluator = ctx.evaluator
    link = graph.link
    assert link.frozen
    assert link.ids_to("import", [("no.such", "name")]) == b""
    assert link.ids_spelled("import", ["no_such_name"]) == b""
    assert link.ids_from("import", "no.such") == b""
    assert link.source_modules("no-such-kind") == []
    assert link.ids_from("import", "core.a") != b""
    assert evaluator.conflicts() == []


def test_rules_refuse_rows_another_plan_prepared(tmp_path: Path) -> None:
    """Two plans can share one link: what one evaluator prepared answers only that evaluator."""
    graph = cross_graph()
    contexts = []
    for name in ("first", "second"):
        (tmp_path / name).mkdir()
        ctx = engine_of(config_from(tmp_path / name, CROSS), graph, tmp_path / name).rule_context()
        assert isinstance(ctx, NativeRuleContext)
        contexts.append(ctx)
    first, second = contexts
    at = first.plan.index["cross"]
    prepared, _ = second.evaluator.prepare([at])
    with pytest.raises(ValueError, match="prepared rows of other rules"):
        first.evaluator.judge(at, prepared)
    # The rows stay with the plan that prepared them.
    assert second.evaluator.judge(at, prepared) == first.evaluator.judge(at)


def judged_rows(tmp_path: Path, graph: NativeGraph) -> tuple[object, object]:
    """What a fresh evaluator over `graph` judges of rule `cross`: its columns and conflicts."""
    tmp_path.mkdir(exist_ok=True)
    ctx = engine_of(config_from(tmp_path, CROSS), graph, tmp_path).rule_context()
    assert isinstance(ctx, NativeRuleContext)
    return ctx.evaluator.judge(ctx.plan.index["cross"])


def test_the_evaluators_of_two_links_interleaved_answer_as_each_alone(tmp_path: Path) -> None:
    """Two snapshots side by side: what one link's rules answer does not depend on what the
    other's did in between, nor on which was made first."""
    crossing = cross_graph()
    within = native_graph(GraphBuilder().module("core.a", "core.b").edge("import", "core.a", "core.b").graph)
    contexts = []
    for name, graph in (("crossing", crossing), ("within", within)):
        (tmp_path / name).mkdir()
        ctx = engine_of(config_from(tmp_path / name, CROSS), graph, tmp_path / name).rule_context()
        assert isinstance(ctx, NativeRuleContext)
        contexts.append(ctx)
    first, second = contexts
    at = first.plan.index["cross"]
    interleaved = [
        first.evaluator.judge(at),
        second.evaluator.judge(at),
        first.evaluator.judge(at),
        second.evaluator.judge(at),
    ]
    alone = [judged_rows(tmp_path / "alone-crossing", crossing), judged_rows(tmp_path / "alone-within", within)]
    assert interleaved == [*alone, *alone]
    assert alone[0] != alone[1]


def test_a_trace_dump_after_the_run_adds_no_name(tmp_path: Path) -> None:
    """The trace dump runs after the rules (`record_dependencies`, predict's dump): it looks the
    modules an edge's surface spells up and interns none of its parts, so the rules made over the
    frozen link still read it."""
    graph = native_graph(
        GraphBuilder()
        .module("core.a", "products.billing.logic")
        .edge("import", "core.a", "products.billing.logic", "products.billing.logic.unseen_helper")
        .graph,
        trace=True,
    )
    ctx = engine_of(config_from(tmp_path, CROSS), graph, tmp_path).rule_context()
    assert isinstance(ctx, NativeRuleContext)
    evaluator = ctx.evaluator
    assert graph.link.frozen
    traces = tmp_path / "traces.jsonl"
    graph.link.write_traces(str(traces))
    assert evaluator.conflicts() == []
    assert '"unseen_helper"' in traces.read_text()


def test_resolutions_and_row_queries_refuse_a_frozen_link(tmp_path: Path) -> None:
    """Every row query raises once the link is frozen, before it reads or interns a name: the rules
    made over it still read it."""
    graph = cross_graph()
    ctx = engine_of(config_from(tmp_path, CROSS), graph, tmp_path).rule_context()
    assert isinstance(ctx, NativeRuleContext)
    evaluator = ctx.evaluator
    link = graph.link
    assert link.frozen
    queries = [
        lambda: link.resolve_name("core.a", "a_name_the_link_lacks"),
        lambda: link.resolve_dotted("core.a.a_name_the_link_lacks"),
        lambda: link.subclasses("a.class.the.link.lacks"),
    ]
    for query in queries:
        with pytest.raises(ValueError, match="the link is frozen for the rules"):
            query()
    assert evaluator.conflicts() == []


COVERED = (
    CROSS
    + """
[rules.watched]
primitive = "coverage"
covers = ["edge.kind == 'import': dst"]
inputs = { adapter = "turbo", task = "contract-check" }
identity = "entity"
growth_key = ["subject"]
"""
)


def test_coverage_refuses_rows_another_plan_prepared(tmp_path: Path) -> None:
    """`coverage` takes what `prepare` kept only from the evaluator that prepared it, as `judge` does."""
    graph = cross_graph()
    contexts = []
    for name in ("first", "second"):
        root = tmp_path / name
        (root / "products/billing").mkdir(parents=True)
        (root / "products/billing/package.json").write_text(
            '{"name": "billing", "scripts": {"contract-check": "true"}}'
        )
        ctx = engine_of(config_from(root, COVERED), graph, root).rule_context()
        assert isinstance(ctx, NativeRuleContext)
        contexts.append(ctx)
    first, second = contexts
    at = first.plan.index["watched"]
    prepared, _ = second.evaluator.prepare([at])
    with pytest.raises(ValueError, match="prepared rows of other rules"):
        first.evaluator.coverage(at, [None], prepared)


def test_explain_names_a_rule_or_edge_the_link_lacks(tmp_path: Path) -> None:
    graph = cross_graph()
    ctx = engine_of(config_from(tmp_path, CROSS), graph, tmp_path).rule_context()
    assert isinstance(ctx, NativeRuleContext)
    at = ctx.plan.index["cross"]
    with pytest.raises(ValueError, match="no edge 1000 in the link"):
        ctx.evaluator.explain_edge(at, 1000)
    with pytest.raises(ValueError, match="no edge 1000 in the link"):
        ctx.evaluator.edge_offers(at, 1000)
    with pytest.raises(ValueError, match="no rule 1000 in the plan"):
        ctx.evaluator.explain_edge(1000, 0)


CYCLED = (
    CROSS
    + """
[roles]
group = "package"

[rules.no-cycles]
primitive = "cycle"
view = "packages"
select = "src.package != dst.package"
identity = "package-pair"
growth_key = ["src.package", "dst.package"]
"""
)


def test_cycle_identities_name_an_edge_or_destination_the_link_lacks(tmp_path: Path) -> None:
    graph = cross_graph()
    ctx = engine_of(config_from(tmp_path, CYCLED), graph, tmp_path).rule_context()
    assert isinstance(ctx, NativeRuleContext)
    at = ctx.plan.index["no-cycles"]
    with pytest.raises(ValueError, match="no edge 1000 in the link"):
        ctx.evaluator.cycle_identities(at, [(1000, 0)])
    with pytest.raises(ValueError, match="no destination 5 of edge 0"):
        ctx.evaluator.cycle_identities(at, [(0, 5)])
