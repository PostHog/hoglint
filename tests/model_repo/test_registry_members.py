"""A declared registry loader that imports one module by the name its caller passes loads one of its
registries' files (D221, on the Isolated dynamic-import rule): its computed import is one resolved
`dynamic-import` edge to each file of the registry or registries the config declares it on, and its
callers need no registry name, whatever they pass. The shape of the path must fit the registry's glob:
a value the loader was handed alone (a parameter, a call of parameters), or a literal head, one such
piece and the rest. Every shape that only looks like one of these keeps its unresolved edge."""

from __future__ import annotations

from typing import Any

import pytest

from hoglint.model import Edge, Resolution

from model_repo.test_import_channels import REACHED_DYNAMIC_IMPORTS, answer_of

SOURCES = "backend/sources/__init__.py"
VENDORS = {
    "backend/sources/stripe/__init__.py": "",
    "backend/sources/stripe/source.py": "class Stripe:\n    pass\n",
    "backend/sources/stripe/_config.py": "class StripeConfig:\n    pass\n",
    "backend/sources/hubspot/__init__.py": "",
    "backend/sources/hubspot/source.py": "class Hubspot:\n    pass\n",
    "backend/configs/__init__.py": "",
    "backend/configs/hubspot.py": "class HubspotConfig:\n    pass\n",
}
SOURCE_MODULES = {"products.{p}.backend.sources.stripe.source", "products.{p}.backend.sources.hubspot.source"}
# `configs/*.py` matches the package's `__init__.py` too.
CONFIG_MODULES = {
    "products.{p}.backend.configs",
    "products.{p}.backend.configs.hubspot",
    "products.{p}.backend.sources.stripe._config",
}
# The product's facade calls the loader with a name it computes: no registry name.
CALLER = (
    "from products.{p}.backend.sources import {loader}\n\n\n"
    'def load(kind):\n    return {loader}(f"products.{p}.backend.sources.{{kind}}.source")\n'
)
READ_LOAD = "from products.{p}.backend.facade.api import load\n\n\ndef read():\n    return load\n"


def loader_product(body: str, loader: str = "load_source", caller: bool = True) -> dict[str, str]:
    """A product whose `sources` package defines `body`, and whose facade calls `loader`."""
    files = {**VENDORS, SOURCES: "import importlib\n\n\n" + body}
    if caller:
        files["backend/facade/api.py"] = CALLER.format(p="{p}", loader=loader)
    return files


def source_registry(p: str) -> str:
    return (
        f"[registries.{p}_sources]\n"
        f'loader    = "products.{p}.backend.sources.load_source"\n'
        f'module    = "products/{p}/backend/sources/*/source.py"\n'
        'attribute = "__all__"\n'
        'lifecycle = "on-demand"\n\n'
    )


def config_registries(p: str) -> str:
    return (
        f"[registries.{p}_configs]\n"
        f'loader    = "products.{p}.backend.sources.load_config"\n'
        f'module    = "products/{p}/backend/configs/*.py"\n'
        'attribute = "__all__"\n\n'
        f"[registries.{p}_own_configs]\n"
        f'loader    = "products.{p}.backend.sources.load_config"\n'
        f'module    = "products/{p}/backend/sources/*/_config.py"\n'
        'attribute = "__all__"\n\n'
    )


PARAM = "def load_source(module_path):\n    importlib.import_module(module_path)\n"
FSTRING = 'def load_source(name):\n    importlib.import_module(f"products.{p}.backend.sources.{name}.source")\n'
PLUS = 'def load_source(name):\n    importlib.import_module("products.{p}.backend.sources." + name + ".source")\n'
CALL = (
    "def config_name(source):\n    return source\n\n\n"
    "def load_config(source):\n    return importlib.import_module(config_name(source))\n"
)

# A registry of many vendors: the reading stays linear in its files.
MANY = 1000
MANY_VENDORS = {
    path: text
    for vendor in range(MANY)
    for path, text in ((f"backend/sources/v{vendor}/__init__.py", ""), (f"backend/sources/v{vendor}/source.py", ""))
}
MANY_MODULES = SOURCE_MODULES | {f"products.{{p}}.backend.sources.v{vendor}.source" for vendor in range(MANY)}

# product -> (its files over the skeleton, the core file that reads it)
SHAPES: dict[str, tuple[dict[str, str], str]] = {
    # The loader imports the parameter it was handed, as warehouse_sources' `_load_source` does.
    "rm_param": (loader_product(PARAM), READ_LOAD),
    # A literal head, the parameter as one segment, then the rest of the glob.
    "rm_fstr": (loader_product(FSTRING), READ_LOAD),
    "rm_plus": (loader_product(PLUS), READ_LOAD),
    # A call of the parameter, on two registries, as `get_config_for_source` does.
    "rm_call": (loader_product(CALL, loader="load_config"), READ_LOAD),
    "rm_many": ({**loader_product(FSTRING), **MANY_VENDORS}, READ_LOAD),
    # Near-misses: each keeps its unresolved edge.
    # A head that can leave the glob: any `source` module of the backend.
    "rm_head": (
        loader_product(
            'def load_source(name):\n    importlib.import_module(f"products.{p}.backend.{name}.source")\n', caller=False
        ),
        READ_LOAD,
    ),
    # Two pieces: a name with extra dots.
    "rm_dots": (
        loader_product(
            "def load_source(group, name):\n"
            '    importlib.import_module(f"products.{p}.backend.sources.{group}.{name}.source")\n',
            caller=False,
        ),
        READ_LOAD,
    ),
    # A module of the snapshot with the glob's head and end that the glob does not match.
    "rm_out": (
        {
            **loader_product(FSTRING, caller=False),
            "backend/sources/nested/__init__.py": "",
            "backend/sources/nested/deep/__init__.py": "",
            "backend/sources/nested/deep/source.py": "",
        },
        READ_LOAD,
    ),
    # The import sits outside the declared loader, in a function it calls.
    "rm_inner": (
        loader_product(
            "def load_source(module_path):\n    _import(module_path)\n\n\n"
            "def _import(module_path):\n    importlib.import_module(module_path)\n",
            caller=False,
        ),
        READ_LOAD,
    ),
    # A loader no registry declares.
    "rm_undecl": (loader_product(PARAM, caller=False), READ_LOAD),
    # The computed path is bound to a local that feeds something else too, and a rebound parameter.
    "rm_local": (
        loader_product(
            "def load_source(name):\n"
            '    path = f"products.{p}.backend.sources.{name}.source"\n'
            "    print(path)\n    importlib.import_module(path)\n",
            caller=False,
        ),
        READ_LOAD,
    ),
    "rm_rebind": (
        loader_product(
            "def load_source(module_path):\n    module_path = module_path.lower()\n"
            "    importlib.import_module(module_path)\n",
            caller=False,
        ),
        READ_LOAD,
    ),
}
CONFIG = "".join(config_registries(p) if p == "rm_call" else source_registry(p) for p in SHAPES if p != "rm_undecl")
READ: dict[str, set[str]] = {
    "rm_param": SOURCE_MODULES,
    "rm_fstr": SOURCE_MODULES,
    "rm_plus": SOURCE_MODULES,
    "rm_call": CONFIG_MODULES,
    "rm_many": MANY_MODULES,
}
UNREAD = [p for p in SHAPES if p not in READ]


@pytest.fixture(scope="module")
def members(tmp_path_factory: pytest.TempPathFactory) -> tuple[dict[str, Any], list[Edge]]:
    return answer_of(tmp_path_factory.mktemp("members"), SHAPES, REACHED_DYNAMIC_IMPORTS, CONFIG)


def loads(edges: list[Edge], p: str) -> list[Edge]:
    path = f"products/{p}/{SOURCES}"
    return [edge for edge in edges if edge.kind == "dynamic-import" and edge.site.path == path]


@pytest.mark.parametrize("p", READ)
def test_a_declared_loaders_computed_import_is_an_edge_to_each_file_of_its_registries(
    members: tuple[dict[str, Any], list[Edge]], p: str
) -> None:
    _, edges = members
    found = loads(edges, p)
    assert all(edge.resolution == Resolution.RESOLVED for edge in found), found
    assert {edge.surface for edge in found} == {module.format(p=p) for module in READ[p]}


@pytest.mark.parametrize("p", UNREAD)
def test_a_load_that_only_looks_like_a_members_load_stays_unresolved(
    members: tuple[dict[str, Any], list[Edge]], p: str
) -> None:
    _, edges = members
    assert [edge.resolution for edge in loads(edges, p)] == [Resolution.UNRESOLVED]


def test_the_isolated_rule_passes_a_product_whose_callers_pass_any_name(
    members: tuple[dict[str, Any], list[Edge]],
) -> None:
    answer, _ = members
    groups = answer["groups"]
    reasons = {p: groups[p]["reasons"] for p in SHAPES}
    assert all(groups[p]["passes"] for p in READ), reasons
    # An unread load outside a declared loader costs the skip; one inside a declared loader is the
    # `dynamic-imports` unknown, which the Isolated rule leaves to the registry (D198).
    assert not groups["rm_inner"]["passes"], reasons
    assert not groups["rm_undecl"]["passes"], reasons
    closure = groups["rm_param"]["closure"]
    assert "products/rm_param/backend/sources/stripe/source.py" in closure
    assert "products/rm_call/backend/sources/stripe/_config.py" in groups["rm_call"]["closure"]
