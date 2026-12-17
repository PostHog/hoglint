"""A loader call whose module the file names exactly is no unknown (D219 and D220, on the Isolated
dynamic-import rule): a PEP 562 `__getattr__` that loads a value of its module-level lazy map, under
a literal head, a constant prefix, an f-string or a `startswith` pick, and a relative literal or map
value with the file's own `__name__` as the package. Each read gives one resolved `dynamic-import` edge per
module the call can load. Every shape that only looks like one of these keeps its unresolved edge."""

from __future__ import annotations

from typing import Any

import pytest

from hoglint.model import Edge, Resolution

from model_repo.test_import_channels import REACHED_DYNAMIC_IMPORTS, answer_of

API = "backend/facade/api.py"
PACKAGE = "backend/facade/__init__.py"
LOADER = "backend/facade/loader.py"
OTHER = {"backend/other.py": "class Other:\n    pass\n"}
READ_THING = "from products.{p}.backend.facade.api import Thing\n\n\ndef read():\n    return Thing\n"
READ_INFO = "from products.{p}.backend.facade import info\n\n\ndef read():\n    return info\n"
LAZY = '_LAZY = {\n    "Thing": "logic",\n    "run": "logic",\n    "Other": "other",\n}\n'
GETATTR = (
    "def __getattr__(name):\n    module = _LAZY.get(name)\n    if module is None:\n        raise AttributeError(name)\n"
)


def lazy_facade(body: str, head: str = "", lazy: str = LAZY, tail: str = "") -> dict[str, str]:
    """A product whose facade serves `Thing` (logic) and `Other` (other) through a lazy map."""
    text = "import importlib\n\n" + head + lazy + "\n__all__ = sorted(_LAZY)\n" + tail + "\n\n" + body
    return {**OTHER, API: text}


def relative_facade(call: str, head: str = "") -> dict[str, str]:
    """A product whose package facade loads its `api` module on first use, by a relative name."""
    return {
        PACKAGE: "import importlib\n\n"
        + head
        + '_NAMES = frozenset({"info"})\n\n\n'
        + "def __getattr__(name):\n    if name not in _NAMES:\n        raise AttributeError(name)\n"
        + f"    value = getattr({call}, name)\n    globals()[name] = value\n    return value\n"
    }


PREFIX = '_B = "products.{p}.backend."\n'
TOOLS = (
    'import importlib\n\n_TOOLS = {{"info": ".api", "Thing": "products.{{p}}.backend.logic"}}\n\n\n'
    "def __getattr__(name):\n    submodule = _TOOLS.get(name)\n    if submodule is None:\n"
    "        raise AttributeError(name)\n"
    "    return getattr(importlib.import_module(submodule, {package}), name)\n"
)
RETURN = "    return getattr(importlib.import_module({}), name)\n"
ABSOLUTE = (
    "import importlib\n\n"
    '_MODULES = {"Thing": "products.{p}.backend.logic", "Other": "products.{p}.backend.other"}\n'
    '__all__ = sorted((*_MODULES, "info"))\n\n\n'
    "def info():\n    return 1\n\n\n"
)
RELATIVE_GET = (
    'import importlib\n\n_TOOLS = {"info": "api"}\n\n\n'
    "def __getattr__(name):\n    submodule = _TOOLS.get(name)\n"
    '    return getattr(importlib.import_module(f".{submodule}", __name__), name)\n'
)
# Another file of the product writes the facade's `__name__`, or any of its names.
NAME_WRITE = 'from products.{p}.backend import facade\n\nfacade.__name__ = "other"\n'
ANY_WRITE = "from products.{p}.backend import facade\n\n\ndef patch(key, value):\n    setattr(facade, key, value)\n"
# Another file changes the facade's lazy map in place, which the facade itself never shows.
PATCH = "backend/patch.py"
PLUS = lazy_facade(GETATTR + RETURN.format("_B + module"), PREFIX)
ITEM_WRITE = 'from products.{p}.backend.facade.api import _LAZY\n\n\ndef patch():\n    _LAZY["Thing"] = "elsewhere"\n'
UPDATE = (
    "from products.{p}.backend.facade.api import _LAZY as table\n\n\n"
    'def patch():\n    table.update(Thing="elsewhere")\n'
)
ATTRIBUTE_WRITE = (
    'from products.{p}.backend.facade import api\n\n\ndef patch():\n    api._LAZY["Thing"] = "elsewhere"\n'
)
STAR_WRITE = 'from products.{p}.backend.facade.api import *\n\n\ndef patch():\n    MODULES["Thing"] = "elsewhere"\n'
# Reads of the facade that never reach its map.
OTHER_READS = (
    "from products.{p}.backend.facade import api\nfrom products.{p}.backend.facade.api import _B\n\n\n"
    "def read():\n    return api.Thing, _B\n"
)

# The prefix imported from another module of the product: the loader reads what that module holds.
PREFIXES = "backend/facade/prefixes.py"
IMPORTED = lazy_facade(GETATTR + RETURN.format("_B + module"), "from products.{p}.backend.facade.prefixes import _B\n")
# The prefix module changes `_B` through `global` in a function it runs before the facade imports it:
# by an assignment, an unpacking, a loop or an import.
SWAP = "\n\ndef swap():\n    global _B\n    {}\n\n\nswap()\n"
# Another file writes the prefix module's `_B`.
PREFIX_WRITE = 'from products.{p}.backend.facade import prefixes\n\nprefixes._B = "products.{p}.elsewhere."\n'


def public_facade(head: str = "") -> dict[str, str]:
    """A facade whose lazy map has a public name, so a star import of it binds the map."""
    return {
        **OTHER,
        API: "import importlib\n\n"
        + head
        + 'MODULES = {"Thing": "products.{p}.backend.logic", "Other": "products.{p}.backend.other"}\n\n\n'
        + "def __getattr__(name):\n    module = MODULES.get(name)\n    if module is None:\n"
        + "        raise AttributeError(name)\n"
        + RETURN.format("module"),
    }


def fields(name: str, count: int) -> str:
    """An f-string of `count` fields, each the name."""
    return 'f"' + ("{" + name + "}") * count + '"'


# product -> (its files over the skeleton, the core file that reads it), with where the call is
SHAPES: dict[str, tuple[dict[str, str], str]] = {
    # 1: a constant prefix plus the value (`_B + module`), the map read by `__all__` too.
    "lz_plus": (lazy_facade(GETATTR + RETURN.format("_B + module"), PREFIX), READ_THING),
    # 1: an f-string with a literal head, the value looked up by `[]` under `except KeyError`.
    "lz_fstr": (
        lazy_facade(
            "def __getattr__(name):\n    try:\n        path = _LAZY[name]\n"
            "    except KeyError:\n        raise AttributeError(name) from None\n"
            '    module = importlib.import_module(f"products.{p}.backend.{path}")\n'
            "    return getattr(module, name)\n"
        ),
        READ_THING,
    ),
    # 1: absolute values loaded as they are; the map unpacked into `__all__`.
    "lz_abs": (
        {
            **OTHER,
            API: ABSOLUTE + "def __getattr__(name):\n    module = _MODULES.get(name)\n    if module is None:\n"
            "        raise AttributeError(name)\n" + RETURN.format("module"),
        },
        READ_THING,
    ),
    # 1: the lookup written in the argument itself, by `[]` and by `.get`.
    "lz_dsub": (lazy_facade("def __getattr__(name):\n" + RETURN.format("_B + _LAZY[name]"), PREFIX), READ_THING),
    "lz_dget": (
        {**OTHER, API: ABSOLUTE + "def __getattr__(name):\n" + RETURN.format("_MODULES.get(name)")},
        READ_THING,
    ),
    # 1: a `startswith` pick between an absolute value and one under the prefix.
    "lz_pick": (
        lazy_facade(
            GETATTR
            + '    target = module if module.startswith("products.") else _B + module\n'
            + RETURN.format("target"),
            PREFIX,
            '_LAZY = {"Thing": "logic", "Other": "products.{p}.backend.other"}\n',
        ),
        READ_THING,
    ),
    # 2: a relative literal with the file's own `__name__` as the package, by position and keyword.
    "lz_rel": (relative_facade('importlib.import_module(".api", __name__)'), READ_INFO),
    "lz_relkw": (relative_facade('importlib.import_module(".api", package=__name__)'), READ_INFO),
    # 1 and 2: relative and absolute values loaded with the file's own `__name__` as the package.
    "lz_relv": ({PACKAGE: TOOLS.format(package="__name__")}, READ_INFO),
    # 2: an unguarded `.get` in a relative f-string; no `None` module next to the package.
    "lz_relf": ({PACKAGE: RELATIVE_GET}, READ_INFO),
    # 1: a private map other files never reach, though they read the facade, and a public map
    # an `__all__` keeps out of a star import.
    "lz_xpriv": ({**PLUS, PATCH: OTHER_READS}, READ_THING),
    "lz_xall": ({**public_facade('__all__ = ["Thing", "Other"]\n'), PATCH: STAR_WRITE}, READ_THING),
    # 1: a prefix imported from a module that binds it once and nothing rewrites.
    "lz_imp": ({**IMPORTED, PREFIXES: PREFIX}, READ_THING),
    # Near-misses: each keeps its unresolved edge.
    # The key, not a value of the map.
    "lz_key": (lazy_facade(GETATTR + RETURN.format("_B + name"), PREFIX), READ_THING),
    # A default outside the map.
    "lz_dflt": (
        lazy_facade(
            'def __getattr__(name):\n    module = _LAZY.get(name, "logic")\n' + RETURN.format("_B + module"), PREFIX
        ),
        READ_THING,
    ),
    # An `else` branch that builds the path from something else.
    "lz_else": (
        lazy_facade(
            "def __getattr__(name):\n    if name in _LAZY:\n        target = _B + _LAZY[name]\n"
            "    else:\n        target = _B + name\n" + RETURN.format("target"),
            PREFIX,
        ),
        READ_THING,
    ),
    # Two lookups in the same map: a pair of values the map never pairs.
    "lz_two": (
        lazy_facade(
            GETATTR + '    extra = _LAZY.get("run")\n' + RETURN.format('f"products.{p}.backend.{module}.{extra}"')
        ),
        READ_THING,
    ),
    "lz_dtwo": (
        lazy_facade("def __getattr__(name):\n" + RETURN.format('f"{_B}{_LAZY[name]}.{_LAZY.get(name)}"'), PREFIX),
        READ_THING,
    ),
    # Aliases that repeat the value in many fields (8 x 8 x 8 pieces), and a walk past its steps.
    "lz_wide": (
        lazy_facade(
            GETATTR
            + f"    a = {fields('module', 8)}\n    b = {fields('a', 8)}\n    c = {fields('b', 8)}\n"
            + RETURN.format("c"),
        ),
        READ_THING,
    ),
    "lz_long": (
        lazy_facade(GETATTR + '    e = f""\n' + RETURN.format('f"{_B}{module}' + "{e}" * 300 + '"'), PREFIX),
        READ_THING,
    ),
    # A pick whose other branch is no value of the map.
    "lz_pickn": (
        lazy_facade(
            GETATTR + '    target = module if module.startswith("logic") else name\n' + RETURN.format("target"),
            PREFIX,
        ),
        READ_THING,
    ),
    # A rebound map, a mutated map, a map a function rebinds through `global`.
    "lz_rebind": (
        lazy_facade(GETATTR + RETURN.format("_B + module"), PREFIX, tail='_LAZY = {**_LAZY, "Extra": "elsewhere"}\n'),
        READ_THING,
    ),
    "lz_mut": (
        lazy_facade(GETATTR + RETURN.format("_B + module"), PREFIX, tail='_LAZY["Extra"] = "elsewhere"\n'),
        READ_THING,
    ),
    "lz_upd": (
        lazy_facade(GETATTR + RETURN.format("_B + module"), PREFIX, tail='_LAZY.update(Extra="elsewhere")\n'),
        READ_THING,
    ),
    "lz_glob": (
        lazy_facade(
            GETATTR + RETURN.format("_B + module") + "\n\ndef swap(value):\n    global _LAZY\n    _LAZY = value\n",
            PREFIX,
        ),
        READ_THING,
    ),
    # Another file reaches the map, and may change it in place: an item write, an `.update`
    # through an alias, an item write through the module, a star import that binds the map.
    "lz_xitem": ({**PLUS, PATCH: ITEM_WRITE}, READ_THING),
    "lz_xupd": ({**PLUS, PATCH: UPDATE}, READ_THING),
    "lz_xattr": ({**PLUS, PATCH: ATTRIBUTE_WRITE}, READ_THING),
    # The shared scan must include later, differently named maps. A dotted
    # prefix alone must leave the shorter map readable.
    "lz_xlong": (
        {
            **{k: v.replace("_LAZY", "_LAZY_MORE") for k, v in PLUS.items()},
            PATCH: ATTRIBUTE_WRITE.replace("_LAZY", "_LAZY_MORE"),
        },
        READ_THING,
    ),
    "lz_prefix": ({**PLUS, PATCH: ATTRIBUTE_WRITE.replace("_LAZY", "_LAZY_MORE")}, READ_THING),
    "lz_xstar": ({**public_facade(), PATCH: STAR_WRITE}, READ_THING),
    # A prefix the module binds twice.
    "lz_pre2": (
        lazy_facade(GETATTR + RETURN.format("_B + module"), PREFIX + '_B = _B + "x."\n'),
        READ_THING,
    ),
    # An imported prefix its own module rewrites through `global`, another file writes, or the
    # module binds a second time (a loop, a branch).
    "lz_impg": ({**IMPORTED, PREFIXES: PREFIX + SWAP.format('_B = "products.{p}.elsewhere."')}, READ_THING),
    "lz_impu": ({**IMPORTED, PREFIXES: PREFIX + SWAP.format('_B, _ = "products.{p}.elsewhere.", 1')}, READ_THING),
    "lz_impl": (
        {**IMPORTED, PREFIXES: PREFIX + SWAP.format('for _B in ("products.{p}.elsewhere.",):\n        pass')},
        READ_THING,
    ),
    "lz_impm": ({**IMPORTED, PREFIXES: PREFIX + SWAP.format("import os as _B")}, READ_THING),
    "lz_impx": ({**IMPORTED, PREFIXES: PREFIX, PATCH: PREFIX_WRITE}, READ_THING),
    "lz_impf": ({**IMPORTED, PREFIXES: PREFIX + 'for _B in ("products.{p}.elsewhere.",):\n    pass\n'}, READ_THING),
    "lz_impb": (
        {
            **IMPORTED,
            PREFIXES: 'import os\n\nif os.environ.get("X"):\n    _B = "products.{p}.elsewhere."\nelse:\n    ' + PREFIX,
        },
        READ_THING,
    ),
    # A module that sets its own `__name__`, and a package argument that is not `__name__`.
    "lz_reln": (
        relative_facade('importlib.import_module(".api", __name__)', '__name__ = "products.{p}.backend.facade"\n'),
        READ_INFO,
    ),
    # Another file writes the package's `__name__`, or may write any name of it.
    "lz_relw": (
        {**relative_facade('importlib.import_module(".api", __name__)'), "backend/setter.py": NAME_WRITE},
        READ_INFO,
    ),
    "lz_relx": (
        {**relative_facade('importlib.import_module(".api", __name__)'), "backend/setter.py": ANY_WRITE},
        READ_INFO,
    ),
    # A key the map lacks loads `.None`, anchored at the package: a module of the snapshot.
    "lz_relnone": ({PACKAGE: RELATIVE_GET, "backend/facade/None.py": "info = 1\n"}, READ_INFO),
    "lz_relp": (relative_facade('importlib.import_module(".api", __package__)'), READ_INFO),
    "lz_rell": (relative_facade('importlib.import_module(".api", "products.{p}.backend.facade")'), READ_INFO),
    # Relative values with a package that is not `__name__`.
    "lz_relvp": ({PACKAGE: TOOLS.format(package="__package__")}, READ_INFO),
    # A plain module: Python anchors at the module itself, which is no package.
    "lz_relm": (
        {LOADER: relative_facade('importlib.import_module(".api", __name__)')[PACKAGE]},
        "from products.{p}.backend.facade.loader import info\n\n\ndef read():\n    return info\n",
    ),
}
READ: dict[str, tuple[str, set[str]]] = {
    "lz_plus": (API, {"products.lz_plus.backend.logic", "products.lz_plus.backend.other"}),
    "lz_fstr": (API, {"products.lz_fstr.backend.logic", "products.lz_fstr.backend.other"}),
    "lz_abs": (API, {"products.lz_abs.backend.logic", "products.lz_abs.backend.other"}),
    "lz_pick": (API, {"products.lz_pick.backend.logic", "products.lz_pick.backend.other"}),
    "lz_rel": (PACKAGE, {"products.lz_rel.backend.facade.api"}),
    "lz_relkw": (PACKAGE, {"products.lz_relkw.backend.facade.api"}),
    "lz_relv": (PACKAGE, {"products.lz_relv.backend.facade.api", "products.lz_relv.backend.logic"}),
    "lz_dsub": (API, {"products.lz_dsub.backend.logic", "products.lz_dsub.backend.other"}),
    "lz_dget": (API, {"products.lz_dget.backend.logic", "products.lz_dget.backend.other"}),
    "lz_relf": (PACKAGE, {"products.lz_relf.backend.facade.api"}),
    "lz_prefix": (API, {"products.lz_prefix.backend.logic", "products.lz_prefix.backend.other"}),
    "lz_xpriv": (API, {"products.lz_xpriv.backend.logic", "products.lz_xpriv.backend.other"}),
    "lz_xall": (API, {"products.lz_xall.backend.logic", "products.lz_xall.backend.other"}),
    "lz_imp": (API, {"products.lz_imp.backend.logic", "products.lz_imp.backend.other"}),
}
UNREAD: dict[str, str] = {
    p: (LOADER if p == "lz_relm" else PACKAGE if p.startswith("lz_rel") else API) for p in SHAPES if p not in READ
}


@pytest.fixture(scope="module")
def lazy(tmp_path_factory: pytest.TempPathFactory) -> tuple[dict[str, Any], list[Edge]]:
    return answer_of(tmp_path_factory.mktemp("lazy"), SHAPES, REACHED_DYNAMIC_IMPORTS)


def loads(edges: list[Edge], p: str, file: str) -> list[Edge]:
    path = f"products/{p}/{file}"
    return [edge for edge in edges if edge.kind == "dynamic-import" and edge.site.path == path]


@pytest.mark.parametrize("p", READ)
def test_a_load_the_link_can_read_is_an_edge_to_each_module_and_no_unknown(
    lazy: tuple[dict[str, Any], list[Edge]], p: str
) -> None:
    _, edges = lazy
    file, modules = READ[p]
    found = loads(edges, p, file)
    assert all(edge.resolution == Resolution.RESOLVED for edge in found), found
    assert {edge.surface for edge in found} == modules


@pytest.mark.parametrize("p", UNREAD)
def test_a_load_that_only_looks_readable_stays_unresolved(lazy: tuple[dict[str, Any], list[Edge]], p: str) -> None:
    _, edges = lazy
    found = loads(edges, p, UNREAD[p])
    assert [edge.resolution for edge in found] == [Resolution.UNRESOLVED]


def test_the_isolated_rule_passes_a_read_lazy_facade_and_fails_an_unread_one(
    lazy: tuple[dict[str, Any], list[Edge]],
) -> None:
    answer, _ = lazy
    groups = answer["groups"]
    reasons = {p: groups[p]["reasons"] for p in SHAPES}
    assert all(groups[p]["passes"] for p in READ), reasons
    assert not any(groups[p]["passes"] for p in UNREAD), reasons
