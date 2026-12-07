"""Selector parsing and validation, and the truth the evaluator gives an entity selector (the
missing-side table, `missing_side.txt`, is read by `src/link/rules/selector.rs`)."""

from __future__ import annotations

import pytest

from hoglint.native.labels import NativeLabeler
from hoglint.rules.engine import Engine
from hoglint.selectors import Catalog, FieldInfo, FieldType, Selector, SelectorError, Truth

from rules.support import GraphBuilder, config_from, native_graph

SELECTED = """
schema = 1

[fields]
package = { type = "id" }
tier = { type = "enum", values = ["core", "product"] }
zone = { type = "zone" }
aliases = { type = "set" }
flag = { type = "bool" }
# outside its domain a field is a known none; inside it, a value nothing sets is unknown
role = { type = "enum", values = ["feature"], required_on = ["other/**"] }
layer = { type = "enum", values = ["graphql"], required_on = ["products/**"] }

[[assign]]
match = "products/{product}/**"
set = { package = "{product}", tier = "product", aliases = ["default", "replica"], flag = true }

[zones]
within = "products/{product}"
backend = { paths = ["backend/**"] }
facade = { parent = "backend", paths = ["backend/facade/**"] }
contracts = { parent = "facade", paths = ["backend/facade/contracts.py"] }
"""
MODULE = "products.billing.backend.facade.contracts"


@pytest.fixture(scope="module")
def labels(tmp_path_factory: pytest.TempPathFactory) -> NativeLabeler:
    root = tmp_path_factory.mktemp("selected")
    engine = Engine(config_from(root, SELECTED), native_graph(GraphBuilder().module(MODULE).graph), root)
    engine.rule_context().find_conflicts()
    return engine.labeler


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("package == 'billing'", Truth.TRUE),
        ("package != 'billing'", Truth.FALSE),
        ("tier in ['core', 'product']", Truth.TRUE),
        ("tier not in ['core', 'product']", Truth.FALSE),
        # a zone includes its ancestors: selecting facade includes contracts
        ("zone == 'facade'", Truth.TRUE),
        ("zone in ['backend'] and not zone in ['facade']", Truth.FALSE),
        # outside its domain a field is a known none, so comparisons are definite
        ("role == 'feature'", Truth.FALSE),
        ("role == none", Truth.TRUE),
        ("not role == 'feature'", Truth.TRUE),
        # inside its domain a missing value is unknown, and unknown never escapes
        ("layer == 'graphql'", Truth.UNKNOWN),
        ("not layer == 'graphql'", Truth.UNKNOWN),
        ("layer == none", Truth.UNKNOWN),
        ("layer == 'graphql' or tier == 'product'", Truth.TRUE),
        ("layer == 'graphql' and tier == 'core'", Truth.FALSE),
        ("layer == 'graphql' or tier == 'core'", Truth.UNKNOWN),
        ("layer startswith 'g'", Truth.UNKNOWN),
        ("layer in ['graphql']", Truth.UNKNOWN),
        ("layer", Truth.UNKNOWN),
        # a set equals each of its items
        ("aliases == 'replica'", Truth.TRUE),
        ("aliases in ['default']", Truth.TRUE),
        ("aliases == 'primary'", Truth.FALSE),
        ("flag", Truth.TRUE),
        ("not flag", Truth.FALSE),
        ("module startswith 'products.billing.backend'", Truth.TRUE),
        # a set read as text is its identity column, whatever the hash seed
        ("aliases startswith 'default,replica'", Truth.TRUE),
        ("package == ['billing']", Truth.TRUE),
        ("true", Truth.TRUE),
    ],
)
def test_three_valued_evaluation(labels: NativeLabeler, source: str, expected: Truth) -> None:
    assert labels.entity_truths(Selector.parse(source), [(MODULE, None, None)]) == [expected]


CATALOG = Catalog(
    {
        "src": {"package": FieldInfo(FieldType.ID), "tier": FieldInfo(FieldType.ENUM, ("core", "product", "leaf"))},
        "dst": {
            "tier": FieldInfo(FieldType.ENUM, ("core", "product", "leaf")),
            "zone": FieldInfo(FieldType.ZONE, ("facade", "logic")),
        },
    }
)


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("dst.teir == 'core'", "did you mean 'dst.tier'"),
        ("dst.tier == 'prodcut'", "did you mean 'product'"),
        ("dst.zone in ['facde']", "did you mean 'facade'"),
        ("src.package ==", "unexpected end"),
        ("src.package == 'a' and", "unexpected end"),
        ("src.package in 'a'", "needs a list"),
    ],
)
def test_validation_rejects_typos(source: str, message: str) -> None:
    with pytest.raises(SelectorError, match=message):
        Selector.parse(source, CATALOG)
