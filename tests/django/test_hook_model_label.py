"""A declared hook that names a model by app label and model name (`app_label` and `model_name` on
its `hooks` table) registers that model as a class argument would (D100), and fails closed when the
label cannot be read."""

from __future__ import annotations

from pathlib import Path

import pytest

from core.support import func_def, import_row
from django_facts import FactRepo
from hoglint.config import ConfigError, load_config
from hoglint.constants import statement_flags
from hoglint.model import Edge, Resolution
from hoglint.packs.django.config import DjangoPackConfig, ModelLabelArgs, hook_problems

# The extractor's statement flags, from the built engine: a missing one fails collection here.
FUNC = statement_flags()["FUNC"]

REGISTER_TYPE = "billing.registry.register_type"
REGISTER_MODEL = "billing.registry.register_model"
REGISTER_PLAIN = "billing.registry.register_plain"
LABEL_ARGS = ModelLabelArgs(app_label=("app_label", 1), model_name=("model_name", 2))

REGISTRY = {
    "billing/registry.py": {
        "defs": [func_def("register_type", 1), func_def("register_model", 2), func_def("register_plain", 3)],
    }
}


def wiring(callee: str, args: list, kws: list) -> dict[str, dict]:
    """`shop/wiring.py`: one call `<callee>(*args, **kws)` in `wire()`, line 5."""
    name = callee.rpartition(".")[2]
    return {
        "shop/wiring.py": {
            "imports": [
                import_row("billing.registry", name, scope=0, flags=FUNC, line=2),
                import_row("shop.models", "Order", scope=0, flags=FUNC, line=3),
            ],
            "defs": [func_def("wire", 1)],
            "callees": [[0, -1, name, 1, 5, 4]],
            "calls": [[0, -1, 5, 4, 0, name, args, kws]],
        }
    }


def registered(callee: str, args: list, kws: list) -> list[Edge]:
    hooks = (REGISTER_TYPE, REGISTER_MODEL, REGISTER_PLAIN)
    graph = FactRepo(REGISTRY, wiring(callee, args, kws)).graph(
        hooks=hooks, hook_model_labels={REGISTER_TYPE: LABEL_ARGS}
    )
    return [edge for edge in graph.by_kind("reference") if edge.shape == "registered"]


def ends(edge: Edge) -> tuple:
    """What a rule judges of a registered edge: its site, its target, how it resolved."""
    site = edge.site
    return (
        site.path,
        site.module,
        site.scope,
        site.line,
        str(edge.target),
        edge.resolution,
        edge.attr("hook"),
        edge.attr("caller"),
    )


SHOP = {"s": "shop"}
ORDER = {"s": "Order"}


def test_a_literal_label_registers_the_model_as_a_class_argument_does() -> None:
    by_class = registered(REGISTER_MODEL, [{"s": "order"}, "Order"], [])
    by_label = registered(REGISTER_TYPE, [{"s": "order"}, SHOP, ORDER], [])

    assert [ends(edge) for edge in by_class] == [
        (
            "shop/wiring.py",
            "billing.registry",
            "register_model",
            5,
            "shop.models.Order",
            Resolution.RESOLVED,
            REGISTER_MODEL,
            "shop.wiring",
        )
    ]
    assert [ends(edge)[4:6] for edge in by_label] == [ends(edge)[4:6] for edge in by_class]
    assert [ends(edge)[:4] for edge in by_label] == [("shop/wiring.py", "billing.registry", "register_type", 5)]
    assert [(edge.surface, edge.attr("target_label"), edge.attr("hook")) for edge in by_label] == [
        ("shop.models.Order", "shop.Order", REGISTER_TYPE)
    ]


@pytest.mark.parametrize(
    ("args", "kws"),
    [
        ([{"s": "order"}, SHOP, ORDER], []),
        ([{"s": "order"}], [["app_label", SHOP], ["model_name", ORDER]]),
        ([{"s": "order"}, SHOP], [["model_name", ORDER]]),
    ],
    ids=["positional", "keyword", "mixed"],
)
def test_the_label_is_read_by_position_and_by_keyword(args: list, kws: list) -> None:
    edges = registered(REGISTER_TYPE, args, kws)

    assert [(edge.attr("target_label"), str(edge.target), edge.resolution) for edge in edges] == [
        ("shop.Order", "shop.models.Order", Resolution.RESOLVED)
    ]


@pytest.mark.parametrize(
    ("args", "kws", "surface"),
    [
        ([{"s": "order"}, "app", ORDER], [], "register_type"),
        ([{"s": "order"}, SHOP], [["model_name", "name"]], "register_type"),
        ([{"s": "order"}, SHOP], [], "register_type"),
        ([{"s": "order"}, {"o": "Starred"}], [], "register_type"),
        ([{"s": "order"}], [[None, "options"]], "register_type"),
        ([{"s": "order"}, SHOP, {"s": "Nope"}], [], "shop.Nope"),
    ],
    ids=["variable", "keyword-variable", "missing", "starred", "spread", "no-such-model"],
)
def test_a_label_hoglint_cannot_read_is_an_unresolved_registration(args: list, kws: list, surface: str) -> None:
    edges = registered(REGISTER_TYPE, args, kws)

    assert [(edge.surface, edge.targets, edge.resolution, edge.site.scope) for edge in edges] == [
        (surface, (), Resolution.UNRESOLVED, "register_type")
    ]


def test_a_hook_without_label_arguments_registers_no_label() -> None:
    assert registered(REGISTER_PLAIN, [{"s": "order"}, SHOP, ORDER], []) == []


def test_the_hooks_table_reads_label_arguments() -> None:
    entry = {"name": REGISTER_TYPE, "callables": [], "app_label": ["app_label", 1], "model_name": ["model_name", 2]}

    config = DjangoPackConfig.from_section({"hooks": [entry, REGISTER_PLAIN]})

    assert config.hooks == (REGISTER_TYPE, REGISTER_PLAIN)
    assert config.hook_model_labels == {REGISTER_TYPE: LABEL_ARGS}
    assert hook_problems([entry]) == []


@pytest.mark.parametrize(
    ("extra", "problem"),
    [
        ({"app_label": ["app_label", 1]}, "both `app_label` and `model_name`, or neither"),
        ({"model_name": [2]}, "both `app_label` and `model_name`, or neither"),
        ({"app_label": [-1], "model_name": [2]}, "`app_label` names one argument"),
        ({"app_label": [], "model_name": [2]}, "`app_label` names one argument"),
        ({"app_label": ["a", "b"], "model_name": [2]}, "`app_label` names one argument"),
        ({"app_label": [1, 2], "model_name": [3]}, "`app_label` names one argument"),
        ({"app_label": [True], "model_name": [2]}, "`app_label` names one argument"),
        ({"app_label": ["app_label", 1], "model_name": "model_name"}, "`model_name` names one argument"),
        ({"app_label": ["label", 1], "model_name": ["label", 2]}, "name two different arguments"),
        ({"app_label": [1], "model_name": ["model_name", 1]}, "name two different arguments"),
        ({"models": [1]}, "a table of `name` and `callables`"),
    ],
)
def test_bad_label_arguments_are_refused(extra: dict, problem: str) -> None:
    problems = hook_problems([{"name": REGISTER_TYPE, "callables": [], **extra}])

    assert len(problems) == 1
    assert problem in problems[0]


def test_the_config_refuses_bad_label_arguments(tmp_path: Path) -> None:
    (tmp_path / "hoglint.toml").write_text(
        'schema = 1\nextends = ["hoglint:django"]\n[django]\nsettings = "x"\n'
        f'hooks = [{{ name = "{REGISTER_TYPE}", callables = [], app_label = [1] }}]\n'
    )

    with pytest.raises(ConfigError, match="both `app_label` and `model_name`, or neither"):
        load_config(tmp_path)


def decorated(dec: object) -> dict[str, dict]:
    """`shop/wiring.py`: def `on_order` under one decorator of `register_type`."""
    return {
        "shop/wiring.py": {
            "imports": [import_row("billing.registry", "register_type")],
            "defs": [func_def("on_order", 3, dec=[dec])],
        }
    }


@pytest.mark.parametrize(
    ("dec", "expected"),
    [
        (
            {"call": "register_type", "args": [{"s": "order"}, SHOP, ORDER]},
            [("shop.models.Order", Resolution.RESOLVED)],
        ),
        ({"call": "register_type", "args": [{"s": "order"}, "app", ORDER]}, [("register_type", Resolution.UNRESOLVED)]),
        ("register_type", [("register_type", Resolution.UNRESOLVED)]),
    ],
    ids=["literal", "variable", "bare"],
)
def test_a_decorator_reads_the_label_as_a_call_does(dec: object, expected: list) -> None:
    graph = FactRepo(REGISTRY, decorated(dec)).graph(
        hooks=(REGISTER_TYPE,), hook_model_labels={REGISTER_TYPE: LABEL_ARGS}
    )

    edges = [edge for edge in graph.by_kind("reference") if edge.shape == "registered"]

    assert [(edge.surface, edge.resolution) for edge in edges] == expected
