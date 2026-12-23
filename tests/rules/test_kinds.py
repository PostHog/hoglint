from __future__ import annotations

from pathlib import Path

import pytest

from hoglint.config import Config
from hoglint.index import GraphIndex
from hoglint.model import Graph, Resolution
from hoglint.native.labels import NativeLabeler

from rules.engines import engine_of
from rules.support import GraphBuilder, config_from, native_graph

CONFIG = """
schema = 1

[fields]
package = { type = "id" }

[[assign]]
match = "app/**"
set = { package = "app" }

[kinds]
model = { subclass_of = "django.db.models.Model", abstract = false }
manager = { subclass_of = "django.db.models.Manager", abstract = false }
cell = { decorated_by = "lib.cell_silo_model" }
handler = { decl = "function", decorated_by = "lib.handler" }
"""

MODEL = "django.db.models.Model"
MANAGER = "django.db.models.Manager"


def graph_builder() -> GraphBuilder:
    builder = GraphBuilder().module("app.models", "app.views")
    for name in ("Team", "Base", "Child", "Mystery", "Deep", "Both", "Cell", "AbstractMystery", "MysteryCell"):
        builder.symbol(f"app.models.{name}")
        builder.edge("declares", "app.models", f"app.models.{name}", attrs=(("decl", "class"),))
    builder.symbol("app.models.Base", abstract="true").symbol("app.models.AbstractMystery", abstract="true")
    builder.symbol("app.views.handle", decl="function").symbol("app.views.plain", decl="function")
    bases = [
        ("Team", MODEL),
        ("Base", MODEL),
        ("Child", "app.models.Base"),
        ("Deep", "app.models.Mystery"),
        ("Both", MODEL),
        ("Both", MANAGER),
        ("Cell", MODEL),
    ]
    for owner, base in bases:
        resolution = Resolution.EXTERNAL if base.startswith("django.") else Resolution.RESOLVED
        builder.edge("inherit", "app.models", base, resolution=resolution, attrs=(("class", owner),))
    for owner in ("Mystery", "AbstractMystery", "MysteryCell"):
        builder.edge(
            "inherit",
            "app.models",
            None,
            "somewhere.Unknown",
            resolution=Resolution.UNRESOLVED,
            attrs=(("class", owner),),
        )
    for module, owner, decorator in (
        ("app.models", "Cell", "lib.cell_silo_model"),
        ("app.models", "MysteryCell", "lib.cell_silo_model"),
        ("app.views", "handle", "lib.handler"),
    ):
        builder.edge("decorate", module, decorator, attrs=(("decorated", owner),))
    return builder


def labels_of(config: Config, graph: Graph, root: Path) -> NativeLabeler:
    engine = engine_of(config, native_graph(graph), root)
    engine.rule_context().find_conflicts()
    return engine.labeler


@pytest.mark.parametrize(
    ("module", "symbol", "kind"),
    [
        ("app.models", "app.models.Team", "model"),
        # abstract: `abstract = false` turns it away
        ("app.models", "app.models.Base", "-"),
        # a subclass of a first-party base: a hand-built graph has empty files, so the base's own
        # bases are not read and the kind cannot be told (a run over sources reads them)
        ("app.models", "app.models.Child", "?"),
        # a base that did not resolve: whether it is a model cannot be told
        ("app.models", "app.models.Mystery", "?"),
        ("app.models", "app.models.Deep", "?"),
        # two kinds match: a conflict, read as unknown
        ("app.models", "app.models.Both", "?"),
        ("app.models", "app.models.Cell", "?"),
        # abstract turns `model` away before its unknown base is read
        ("app.models", "app.models.AbstractMystery", "-"),
        # the decorator decides, whatever the unknown base
        ("app.models", "app.models.MysteryCell", "cell"),
        ("app.views", "app.views.handle", "handler"),
        ("app.views", "app.views.plain", "-"),
        # a name without facts has an unknown kind: an entity is first-party
        ("app.models", "app.models.Ghost", "?"),
        (None, "elsewhere.Thing", "?"),
        # a base a spec names is of that kind itself
        (None, MODEL, "model"),
        (None, MANAGER, "manager"),
    ],
)
def test_the_kind_of_each_symbol(tmp_path: Path, module: str | None, symbol: str, kind: str) -> None:
    labels = labels_of(config_from(tmp_path, CONFIG), graph_builder().graph, tmp_path)
    assert labels.entity_identities(("kind",), [(module, symbol, None)]) == [(kind,)]


def test_a_symbol_two_kinds_match_is_a_conflict(tmp_path: Path) -> None:
    labels = labels_of(config_from(tmp_path, CONFIG), graph_builder().graph, tmp_path)
    assert sorted(labels.conflicts) == [
        "app.models.Both: matches kinds model, manager",
        "app.models.Cell: matches kinds model, cell",
    ]
    assert labels.kind_members(labels.config.kinds["model"]) == {
        "app.models.Both",
        "app.models.Cell",
        "app.models.Team",
        MODEL,
    }


LAYOUT = """
[rules.pinned]
primitive = "layout"
on = "symbol"
select = "{pinned}"
require = "package == 'elsewhere'"
identity = ["package", "subject"]
growth_key = ["package"]

[rules.unpinned]
primitive = "layout"
on = "symbol"
select = "{unpinned}"
require = "package == 'elsewhere'"
identity = ["package", "subject"]
growth_key = ["package"]
"""


@pytest.mark.parametrize(
    ("pinned", "unpinned"),
    [
        ("kind == 'model' and package == 'app'", "not kind != 'model' and package == 'app'"),
        ("kind in ['manager', 'handler']", "not kind not in ['manager', 'handler']"),
        ("kind == none", "not kind != none"),
    ],
)
def test_a_layout_rule_that_pins_kind_reads_only_candidates_but_finds_the_same(
    tmp_path: Path, pinned: str, unpinned: str
) -> None:
    graph = graph_builder().graph
    for conflicting in ("app.models.Both", "app.models.Cell"):
        del graph.symbols[conflicting]
    config = config_from(tmp_path, CONFIG + LAYOUT.format(pinned=pinned, unpinned=unpinned))
    runs = engine_of(config, native_graph(graph), tmp_path).run_rules()

    def outcome(rule: str) -> tuple[list[tuple[str, ...]], list[tuple[str, str]]]:
        run = runs[rule]
        return [f.identity for f in run.findings], [(item.key, item.reason) for item in run.incomplete]

    assert outcome("pinned") == outcome("unpinned")
    assert outcome("pinned") != ([], [])


def test_a_base_class_declared_in_a_function_body_is_a_class() -> None:
    graph = (
        GraphBuilder()
        .module("app.models")
        .symbol("app.models.build.Inner")
        .symbol("app.models.build.Outer")
        .edge("inherit", "app.models", "app.models.build.Inner", attrs=(("class", "build.Outer"),))
        .graph
    )
    assert GraphIndex(graph).facts.ancestors("app.models.build.Outer") == (frozenset({"app.models.build.Inner"}), True)
