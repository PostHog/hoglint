"""Ordinary import channels must leave a trace in the Isolated verdict (review of Dec 8, finding 2):
a computed path handed to a path callee or a patch target, a name bound in more than one branch,
and the runtime branch of `if TYPE_CHECKING:`. One small product per shape, laid over a copy of the
model repository with the preset in the derived form, in one `hoglint watched` run. Unknown is never
clean: what the link cannot read is an unresolved edge, and what it can read is watched."""

from __future__ import annotations

import io
import json
import contextlib
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hoglint.cli import Commands
from hoglint.ledger.listing import WorktreeStatus
from hoglint.model import Edge, Resolution
from native.require import native_module

from model_repo.harness import PRESET_IN_TREE, copy_tree, stub_site
from model_repo.test_watched import lay_derived

LOGIC = "class Thing:\n    pass\n\n\ndef run():\n    return 1\n"
SKELETON = {
    "__init__.py": "",
    "product.yaml": "name: {p}\nisolated: true\n",
    "backend/__init__.py": "",
    "backend/logic.py": LOGIC,
    "backend/facade/__init__.py": "",
    "backend/facade/contracts.py": "from dataclasses import dataclass\n\n\n@dataclass\nclass Info:\n    team_id: int\n",
    "backend/facade/api.py": (
        "from products.{p}.backend.facade.contracts import Info\n\n\n"
        "def info(team_id: int) -> Info:\n    return Info(team_id=team_id)\n"
    ),
}
CORE = "posthog/channels"
IMPORT_STRING = "from django.utils.module_loading import import_string\n\n\n"


def branch_pick(first: str, second: str) -> str:
    return f"try:\n    {first}\nexcept ImportError:\n    {second}\n"


TO_LOGIC = "from products.{p}.backend.logic import Thing as pick"
TO_API = "from products.{p}.backend.facade.api import info as pick"
READ_PICK = "from products.{p}.backend.facade.pick import pick\n\n\ndef read():\n    return pick\n"


def many_branches(count: int) -> dict[str, str]:
    """A name bound in `count` arms of an `if` chain, each arm importing it from its own module."""
    files = {f"backend/n{i}.py": LOGIC for i in range(count)}
    arms = [
        f"{'if' if i == 0 else 'elif'} settings.N == {i}:\n    from products.{{p}}.backend.n{i} import Thing as pick\n"
        for i in range(count)
    ]
    files["backend/facade/pick.py"] = "from django.conf import settings\n\n" + "".join(arms)
    return files


# product -> (its files over the skeleton, the core file that reads it, that file's text)
SHAPES: dict[str, tuple[dict[str, str], str]] = {
    # 2a: a subscript of a dict of the file's strings: each string is a place.
    "ch_sub": (
        {},
        IMPORT_STRING
        + 'R = {"a": "products.{p}.backend.logic.Thing"}\n\n\ndef load(k):\n    return import_string(R[k])\n',
    ),
    # 2a: a subscript of a dict another module holds: no string of the file names a module.
    "ch_subx": (
        {},
        IMPORT_STRING + "from posthog.channels import table\n\n\ndef load(k):\n    return import_string(table.R[k])\n",
    ),
    # 2a: an f-string's literal head names a module file.
    "ch_head": ({}, IMPORT_STRING + 'def load(n):\n    return import_string(f"products.{p}.backend.logic.{n}")\n'),
    # 2a: a `+` head names a package: the package is watched, the leaf is unknown.
    "ch_plus": (
        {"backend/jobs/__init__.py": "", "backend/jobs/a.py": LOGIC},
        IMPORT_STRING + 'def load(n):\n    return import_string("products.{p}.backend.jobs." + n)\n',
    ),
    "ch_fmt": (
        {},
        IMPORT_STRING + 'def load(n):\n    return import_string("products.{p}.backend.logic.{}".format(n))\n',
    ),
    "ch_pct": ({}, IMPORT_STRING + 'def load(n):\n    return import_string("products.{p}.backend.logic.%s" % n)\n'),
    # 2a: patch targets; an imported string constant reads as its text.
    "ch_pd": (
        {},
        'from unittest.mock import patch\n\nD = {"a": "products.{p}.backend.logic.run"}\n\n\n'
        "def check(k):\n    with patch(D[k]):\n        pass\n",
    ),
    "ch_pf": ({}, "from unittest.mock import patch\n\n\ndef check(target):\n    with patch(target()):\n        pass\n"),
    "ch_alias": (
        {},
        'from unittest.mock import patch as p\n\n\ndef check():\n    with p("products.{p}.backend.logic.run"):\n        pass\n',
    ),
    "ch_mock": (
        {},
        'from unittest import mock\n\n\ndef check():\n    with mock.patch("products.{p}.backend.logic.run"):\n        pass\n',
    ),
    "ch_const": (
        {},
        "from unittest.mock import patch\n\nfrom posthog.channels.table import TARGET\n\n\n"
        "def check():\n    with patch(TARGET):\n        pass\n",
    ),
    # 2a: the constant is read in the call's own scope: a parameter or a local assignment of the
    # same name shadows the module-level import, and a local import reads its own module.
    "ch_cpar": (
        {},
        "from unittest.mock import patch\n\nfrom posthog.channels.table import TARGET\n\n\n"
        "def check(TARGET):\n    with patch(TARGET):\n        pass\n",
    ),
    "ch_cloc": (
        {},
        "from unittest.mock import patch\n\nfrom posthog.channels.table import TARGET\n\n\n"
        "def check(make):\n    TARGET = make()\n    with patch(TARGET):\n        pass\n",
    ),
    "ch_cimp": (
        {},
        "from unittest.mock import patch\n\nfrom posthog.channels.table import TARGET\n\n\n"
        "def check():\n    from posthog.channels.table2 import TARGET\n\n    with patch(TARGET):\n        pass\n",
    ),
    # 2a, no unknown: an argument vector, an imported dict, a third-party name's attribute, and an
    # HTTP client's `patch` hand no path the file cannot answer.
    "ch_argv": ({}, "import subprocess\n\n\ndef run(n):\n    return subprocess.run([n, '-v'])\n"),
    "ch_dict": (
        {},
        "from unittest import mock\n\nfrom posthog.channels import table\n\n\n"
        "def check():\n    with mock.patch.dict(table.R, {}):\n        pass\n",
    ),
    "ch_ext": (
        {"backend/cached.py": "from django.core.cache import cache\n"},
        'from unittest.mock import patch\n\n\ndef check(m):\n    with patch(f"products.{p}.backend.cached.cache.{m}"):\n        pass\n',
    ),
    # 2a, no unknown: a literal head under a library names a library path, nothing to watch.
    "ch_osp": (
        {},
        'from unittest.mock import patch\n\n\ndef check(name):\n    with patch(f"os.path.{name}"):\n        pass\n',
    ),
    "ch_djx": ({}, IMPORT_STRING + 'def load(x):\n    return import_string(f"django.contrib.{x}")\n'),
    "ch_http": (
        {},
        "from posthog.channels.table import session\n\n\ndef send(url):\n    return session.patch(url())\n",
    ),
    # 2b: a name bound in both branches of a `try`, in both orders, and of an `if`.
    "ch_try": ({"backend/facade/pick.py": branch_pick(TO_LOGIC, TO_API)}, READ_PICK),
    "ch_tryb": ({"backend/facade/pick.py": branch_pick(TO_API, TO_LOGIC)}, READ_PICK),
    "ch_if": (
        {
            "backend/facade/pick.py": (
                f"from django.conf import settings\n\nif settings.DEBUG:\n    {TO_LOGIC}\nelse:\n    {TO_API}\n"
            )
        },
        READ_PICK,
    ),
    # 2b: 16 other bindings are followed; a 17th is past the bound and leaves an unknown.
    "ch_br17": (many_branches(17), READ_PICK),
    "ch_br18": (many_branches(18), READ_PICK),
    # 2d: the else branch of `if TYPE_CHECKING:` runs at import.
    "ch_tc": (
        {
            "backend/runtime.py": LOGIC,
            "backend/facade/api.py": (
                "from typing import TYPE_CHECKING\n\n"
                "from products.{p}.backend.facade.contracts import Info\n\n"
                "if TYPE_CHECKING:\n    from products.{p}.backend.logic import Thing\n"
                "else:\n    from products.{p}.backend.runtime import Thing\n\n\n"
                "def info(team_id: int) -> Info:\n    return Info(team_id=team_id)\n"
            ),
        },
        "from products.{p}.backend.facade.api import info\n\n\ndef read():\n    return info\n",
    ),
    # A computed patch target with nested attributes: the head names an attribute of a class in
    # `logic.py`, a file the run reads although tach strips one name only.
    "ch_nest": (
        {
            "backend/facade/api.py": (
                "from unittest.mock import patch\n\n"
                "from products.{p}.backend.facade.contracts import Info\n\n\n"
                "def info(team_id: int) -> Info:\n    return Info(team_id=team_id)\n\n\n"
                'def check(name):\n    with patch(f"products.{p}.backend.logic.Thing.nested.method_{name}"):\n'
                "        pass\n"
            ),
        },
        "from products.{p}.backend.facade.api import info\n\n\ndef read():\n    return info\n",
    ),
}
TABLE = 'R = {"a": "text"}\nTARGET = "products.ch_const.backend.logic.run"\nsession = object()\n'
TABLE2 = 'TARGET = "products.ch_cimp.backend.logic.run"\n'


def lay(repo: Path, shapes: dict[str, tuple[dict[str, str], str]]) -> None:
    files = {f"{CORE}/__init__.py": "", f"{CORE}/table.py": TABLE, f"{CORE}/table2.py": TABLE2}
    for p, (own, reader) in shapes.items():
        for path, text in {**SKELETON, **own}.items():
            files[f"products/{p}/{path}"] = text.replace("{p}", p)
        files[f"{CORE}/{p}.py"] = reader.replace("{p}", p)
    for path, text in files.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)


def answer_of(
    work: Path, shapes: dict[str, tuple[dict[str, str], str]], preset: str = "", config: str = ""
) -> tuple[dict[str, Any], list[Edge]]:
    """The `watched` answer and the run's edges, with `preset` appended to the preset in the tree
    and the level's `requires` rewritten when it holds a `requires` line, and `config` appended to
    the root config."""
    native_module()
    repo = work / "repo"
    copy_tree(repo)
    lay(repo, shapes)
    lay_derived(repo)
    if config:
        root = repo / "hoglint.toml"
        root.write_text(root.read_text() + "\n" + config)
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    if preset:
        path = repo / PRESET_IN_TREE
        text = path.read_text()
        requires = next(line for line in preset.splitlines() if line.startswith("requires"))
        text = text.replace(ISOLATED_REQUIRES, requires, 1)
        path.write_text(text + "\n" + preset.split(requires, maxsplit=1)[0])
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    WorktreeStatus.taken.pop(repo.resolve(), None)
    (work / "run").mkdir()
    commands = Commands(repo, work / "run")
    out = io.StringIO()
    try:
        with stub_site(), contextlib.redirect_stdout(out), commands.stores.as_current():
            assert commands.watched(None, None, None) == 0
            edges = list(commands.runner.run(repo).graph.edges)
    finally:
        commands.snapshots.close()
    return json.loads(out.getvalue()), edges


@pytest.fixture(scope="module")
def channels(tmp_path_factory: pytest.TempPathFactory) -> tuple[dict[str, Any], list[Edge]]:
    return answer_of(tmp_path_factory.mktemp("channels"), SHAPES)


def unresolved_loads(edges: list[Edge], p: str) -> list[Edge]:
    path = f"{CORE}/{p}.py"
    return [
        edge
        for edge in edges
        if edge.kind == "dynamic-import" and edge.resolution == Resolution.UNRESOLVED and edge.site.path == path
    ]


@pytest.mark.parametrize(
    ("p", "file"),
    [
        ("ch_sub", "backend/logic.py"),
        ("ch_head", "backend/logic.py"),
        ("ch_plus", "backend/jobs/__init__.py"),
        ("ch_fmt", "backend/logic.py"),
        ("ch_pct", "backend/logic.py"),
        ("ch_pd", "backend/logic.py"),
        ("ch_alias", "backend/logic.py"),
        ("ch_mock", "backend/logic.py"),
        ("ch_const", "backend/logic.py"),
    ],
)
def test_a_computed_path_watches_what_it_can_read(
    channels: tuple[dict[str, Any], list[Edge]], p: str, file: str
) -> None:
    answer, _ = channels
    assert f"products/{p}/{file}" in answer["groups"][p]["watched"]


@pytest.mark.parametrize(
    ("p", "unknown"),
    [
        ("ch_sub", False),
        ("ch_subx", True),
        ("ch_head", False),
        ("ch_plus", True),
        ("ch_fmt", False),
        ("ch_pd", False),
        ("ch_pf", True),
        ("ch_alias", False),
        ("ch_const", False),
        ("ch_argv", False),
        ("ch_dict", False),
        ("ch_ext", False),
        ("ch_http", False),
        ("ch_osp", False),
        ("ch_djx", False),
    ],
)
def test_a_computed_path_with_no_candidate_is_an_unresolved_load(
    channels: tuple[dict[str, Any], list[Edge]], p: str, unknown: bool
) -> None:
    _, edges = channels
    assert bool(unresolved_loads(edges, p)) == unknown


@pytest.mark.parametrize(
    ("p", "surfaces"),
    [
        ("ch_const", {"products.ch_const.backend.logic.run"}),
        ("ch_cpar", set()),
        ("ch_cloc", set()),
        ("ch_cimp", {"products.ch_cimp.backend.logic.run"}),
    ],
)
def test_an_imported_constant_is_read_in_the_calls_own_scope(
    channels: tuple[dict[str, Any], list[Edge]], p: str, surfaces: set[str]
) -> None:
    _, edges = channels
    path = f"{CORE}/{p}.py"
    dotted = {edge.surface for edge in edges if edge.kind == "dotted-path" and edge.site.path == path}
    assert dotted == surfaces


@pytest.mark.parametrize("p", ["ch_try", "ch_tryb", "ch_if"])
def test_a_name_bound_in_two_branches_follows_both(channels: tuple[dict[str, Any], list[Edge]], p: str) -> None:
    answer, _ = channels
    assert f"products/{p}/backend/logic.py" in answer["groups"][p]["watched"]


@pytest.mark.parametrize(("p", "unknown"), [("ch_br17", False), ("ch_br18", True)])
def test_a_name_bound_past_the_branch_bound_is_unknown(
    channels: tuple[dict[str, Any], list[Edge]], p: str, unknown: bool
) -> None:
    answer, edges = channels
    path = f"{CORE}/{p}.py"
    unresolved = [
        edge
        for edge in edges
        if edge.kind == "import" and edge.resolution == Resolution.UNRESOLVED and edge.site.path == path
    ]
    assert bool(unresolved) == unknown
    watched = answer["groups"][p]["watched"]
    assert all(f"products/{p}/backend/n{i}.py" in watched for i in range(16))


def test_the_runtime_branch_of_type_checking_is_in_the_closure(channels: tuple[dict[str, Any], list[Edge]]) -> None:
    answer, _ = channels
    closure = answer["groups"]["ch_tc"]["closure"]
    assert "products/ch_tc/backend/runtime.py" in closure
    assert "products/ch_tc/backend/logic.py" not in closure


# 2c: an unresolved dynamic import inside a product that passes. The preset in this repository
# leaves `dynamic-imports` out of the level, so the product passes with the loaded file in no
# closure. The fix is the PostHog preset's (the architect's): the level requires a rule that reads
# the same unknowns outside tests, so a product whose own code loads by a computed name fails and
# one whose only such load sits in its own tests, which run on every change to it, keeps its skip.
ISOLATED_REQUIRES = 'requires     = ["reached-watched", "wiring-watched", "presentation-uses-facade", "has-facade"]'
REACHED_DYNAMIC_IMPORTS = """[rules.isolated-dynamic-imports]
primitive     = "edge"
doc           = "A computed import in a product's own code, outside its tests: the product cannot tell which files it runs."
why           = "The Isolated skip is sound only when every file a product's code runs is known."
kinds         = ["dynamic-import"]
contexts      = { exclude = ["test"] }
from          = "src.registry_loader == none"
deny          = "false"
on_unresolved = "incomplete"
ledger        = false
requires     = ["reached-watched", "wiring-watched", "presentation-uses-facade", "has-facade", "isolated-dynamic-imports"]
"""
LOADS_BY_NAME = (
    "import importlib\n\nfrom products.{p}.backend.facade.contracts import Info\n\n\n"
    "def info(team_id: int) -> Info:\n    return Info(team_id=team_id)\n\n\n"
    'def load(kind):\n    return importlib.import_module("products.{p}.backend.dyn." + kind)\n'
)
DYNAMIC: dict[str, tuple[dict[str, str], str]] = {
    "ch_dyn": (
        {"backend/facade/api.py": LOADS_BY_NAME, "backend/dyn/__init__.py": "", "backend/dyn/small.py": LOGIC},
        "from products.{p}.backend.facade.api import load\n\n\ndef read():\n    return load\n",
    ),
    "ch_dynt": (
        {
            "backend/tests/__init__.py": "",
            "backend/tests/test_load.py": "import importlib\n\n\ndef test_load(n):\n    importlib.import_module(n)\n",
        },
        "from products.{p}.backend.facade.api import info\n\n\ndef read():\n    return info\n",
    ),
}


@pytest.mark.parametrize(
    ("preset", "passes"),
    [("", {"ch_dyn": True, "ch_dynt": True}), (REACHED_DYNAMIC_IMPORTS, {"ch_dyn": False, "ch_dynt": True})],
)
def test_a_dynamic_import_in_a_products_own_code_costs_the_skip_only_through_the_preset(
    tmp_path: Path, preset: str, passes: dict[str, bool]
) -> None:
    answer, _ = answer_of(tmp_path, DYNAMIC, preset)
    groups = answer["groups"]
    assert {p: groups[p]["passes"] for p in DYNAMIC} == passes, {p: groups[p]["reasons"] for p in DYNAMIC}
    assert "products/ch_dyn/backend/dyn/small.py" not in groups["ch_dyn"]["closure"]


def test_a_nested_attribute_head_puts_its_file_in_the_closure(channels: tuple[dict[str, Any], list[Edge]]) -> None:
    answer, _ = channels
    assert "products/ch_nest/backend/logic.py" in answer["groups"]["ch_nest"]["closure"]
