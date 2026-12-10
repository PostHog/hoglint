"""A computed path whose head the link can read statically is no unknown (D217 and D218, on the 0.3.7 pin):
`X.__name__` of an imported module, a file-scope constant assigned once from such a read,
`C.__module__` of an imported first-party class, the file's own `__name__`, and an argument that is
an object, not a path (an imported container built by a builtin constructor, a conditional whose
branches are object reads). Each read gives the dotted-path edge D195 gives a path it can read.
Every shape that only looks like one of these stays an unresolved `dynamic-import` edge."""

from __future__ import annotations

from typing import Any

import pytest

from hoglint.model import Edge
from hoglint.outputs.tach_map import TachMap

from model_repo.test_import_channels import CORE, answer_of, unresolved_loads

PATCH = "from unittest import mock\nfrom unittest.mock import patch\n\n"
KINDS = "BASE = {}\nKINDS: dict[str, int] = dict(BASE)\nNAME = str(1)\nCOPY = BASE.copy()\n"
JOBS = {"backend/jobs/__init__.py": "", "backend/jobs/a.py": "def run():\n    return 1\n"}

# product -> (its files over the skeleton, the core file that reads it)
SHAPES: dict[str, tuple[dict[str, str], str]] = {
    # 1: `X.__name__` of an imported module, in a decorator and in a call.
    "hd_name": (
        {},
        PATCH + "from products.{p}.backend import logic\n\n\n"
        'class TestRun:\n    @patch(f"{logic.__name__}.run")\n    def test_run(self, run):\n        pass\n\n'
        '    def test_with(self):\n        with patch(f"{logic.__name__}.Thing"):\n            pass\n',
    ),
    # 1: `import a.b.c as m` reads the module too.
    "hd_alias": (
        {},
        PATCH + "import products.{p}.backend.logic as logic_module\n\n\n"
        'def check():\n    with patch(f"{logic_module.__name__}.run"):\n        pass\n',
    ),
    # 2: a file-scope constant assigned once from such a read.
    "hd_const": (
        {},
        PATCH + "from products.{p}.backend import logic\n\nMODULE = logic.__name__\n\n\n"
        'class TestRun:\n    def test_run(self):\n        with mock.patch(f"{MODULE}.run", return_value=1):\n            pass\n',
    ),
    # 3: `C.__module__` of an imported first-party class.
    "hd_cls": (
        {},
        PATCH + "from products.{p}.backend.logic import Thing\n\n\n"
        'def check():\n    with patch(f"{Thing.__module__}.run", 1):\n        pass\n',
    ),
    # 4: the file's own `__name__`, handed to a path callee.
    "hd_own": (
        {},
        'import pytest\n\n\ndef helper():\n    return 1\n\n\npytest.register_assert_rewrite(f"{__name__}.helper")\n',
    ),
    # A read head with a tail the link cannot read: the head names a module file, so the leaf is a
    # name in it.
    "hd_tail": (
        {},
        PATCH + "from products.{p}.backend import logic\n\n\n"
        'def check(name):\n    with patch(f"{logic.__name__}.{name}"):\n        pass\n',
    ),
    # 5: an imported container a builtin constructor builds is an object, not a path.
    "hd_dict": (
        {"backend/kinds.py": KINDS},
        PATCH + "from products.{p}.backend import kinds\n\n\n"
        "def check():\n    with patch.dict(kinds.KINDS):\n        pass\n",
    ),
    # 5: a conditional whose branches are object reads.
    "hd_ifx": (
        {},
        "def check(config, name, value):\n    setattr(config.auth if hasattr(config.auth, name) else config, name, value)\n",
    ),
    # Near-misses: each stays unresolved.
    # An imported container its module rebinds through `global`, or another file rebinds: it
    # may be a path by the time the patch runs.
    "hd_dglob": (
        {"backend/kinds.py": KINDS + '\n\ndef swap():\n    global KINDS\n    KINDS = "products.x.run"\n'},
        PATCH + "from products.{p}.backend.kinds import KINDS\n\n\n"
        "def check():\n    with patch(KINDS):\n        pass\n",
    ),
    "hd_dfor": (
        {"backend/kinds.py": KINDS, "backend/setter.py": "from products.{p}.backend import kinds\n\nkinds.KINDS = 1\n"},
        PATCH + "from products.{p}.backend.kinds import KINDS\n\n\n"
        "def check():\n    with patch(KINDS):\n        pass\n",
    ),
    # A read head with a tail, where the head names a package: the leaf is unknown.
    "hd_pkg": (
        JOBS,
        PATCH + "from products.{p}.backend import jobs\n\n\n"
        'def check(name):\n    with patch(f"{jobs.__name__}.{name}"):\n        pass\n',
    ),
    # A parameter named like the module's constant.
    "hd_par": (
        {},
        PATCH + "from products.{p}.backend import logic\n\nMODULE = logic.__name__\n\n\n"
        'def check(MODULE):\n    with patch(f"{MODULE}.run"):\n        pass\n',
    ),
    # A local assignment of the same name.
    "hd_loc": (
        {},
        PATCH + "from products.{p}.backend import logic\n\nMODULE = logic.__name__\n\n\n"
        'def check(make):\n    MODULE = make()\n    with patch(f"{MODULE}.run"):\n        pass\n',
    ),
    # A constant the module binds twice.
    "hd_twice": (
        {},
        PATCH + "from products.{p}.backend import logic\n\nMODULE = logic.__name__\nMODULE = MODULE.upper()\n\n\n"
        'def check():\n    with patch(f"{MODULE}.run"):\n        pass\n',
    ),
    # A constant assigned something else than such a read.
    "hd_other": (
        {},
        PATCH + "from products.{p}.backend import logic\n\nMODULE = logic.__doc__\n\n\n"
        'def check():\n    with patch(f"{MODULE}.run"):\n        pass\n',
    ),
    # `__name__` of a name the link cannot resolve.
    "hd_ghost": ({}, PATCH + 'def check():\n    with patch(f"{ghost.__name__}.run"):\n        pass\n'),
    # `__name__` of a function and of a class: no module path.
    "hd_fn": (
        {},
        PATCH + "from products.{p}.backend.logic import run\n\n\n"
        'def check():\n    with patch(f"{run.__name__}.x"):\n        pass\n',
    ),
    "hd_clsn": (
        {},
        PATCH + "from products.{p}.backend.logic import Thing\n\n\n"
        'def check():\n    with patch(f"{Thing.__name__}.x"):\n        pass\n',
    ),
    # `__module__` of a module and of a third-party class: no value the link knows.
    "hd_modm": (
        {},
        PATCH + "from products.{p}.backend import logic\n\n\n"
        'def check():\n    with patch(f"{logic.__module__}.x"):\n        pass\n',
    ),
    "hd_extm": (
        {},
        PATCH + "from django.db.models import Model\n\n\n"
        'def check():\n    with patch(f"{Model.__module__}.x"):\n        pass\n',
    ),
    # The file's own `__name__` rebound by the module, and a formatted field.
    "hd_ownb": (
        {},
        'import pytest\n\n__name__ = "elsewhere"\n\n\npytest.register_assert_rewrite(f"{__name__}.helper")\n',
    ),
    "hd_conv": (
        {},
        PATCH + "from products.{p}.backend import logic\n\n\n"
        'def check():\n    with patch(f"{logic.__name__!s}.run"):\n        pass\n',
    ),
    # An imported constant whose value is built by a call the link cannot read, and a copy.
    "hd_call": (
        {"backend/kinds.py": KINDS},
        PATCH + "from products.{p}.backend import kinds\n\n\n"
        "def check():\n    with patch.dict(kinds.NAME):\n        pass\n",
    ),
    "hd_copy": (
        {"backend/kinds.py": KINDS},
        PATCH + "from products.{p}.backend import kinds\n\n\n"
        "def check():\n    with patch.dict(kinds.COPY):\n        pass\n",
    ),
    # A conditional with a branch the link cannot read.
    "hd_ifxn": (
        {"backend/kinds.py": KINDS},
        "from products.{p}.backend.kinds import NAME\n\n\n"
        "def check(config, name, value):\n    setattr(NAME if name else config, name, value)\n",
    ),
    # A constructor name a star import may bind: `dict` is the helper's, so the value is no container.
    "hd_star": (
        {
            "backend/helpers.py": "def dict(value):\n    return value\n",
            "backend/kinds.py": "from products.{p}.backend.helpers import *\n\nBASE = {}\nKINDS = dict(BASE)\n",
        },
        PATCH + "from products.{p}.backend import kinds\n\n\n"
        "def check():\n    with patch.dict(kinds.KINDS):\n        pass\n",
    ),
    # A name bound in two branches down the import chain: the reader binds it once, the module it
    # imports from binds it twice, so the value is either module's.
    "hd_brcls": (
        {
            "backend/other.py": "class Thing:\n    pass\n",
            "backend/pick.py": "try:\n    from products.{p}.backend.logic import Thing\n"
            "except ImportError:\n    from products.{p}.backend.other import Thing\n",
        },
        PATCH + "from products.{p}.backend.pick import Thing\n\n\n"
        'def check():\n    with patch(f"{Thing.__module__}.run"):\n        pass\n',
    ),
    "hd_brmod": (
        {
            "backend/other.py": "def run():\n    return 2\n",
            "backend/pick.py": "try:\n    from products.{p}.backend import logic as impl\n"
            "except ImportError:\n    from products.{p}.backend import other as impl\n",
        },
        PATCH + "from products.{p}.backend.pick import impl\n\n\n"
        'def check():\n    with patch(f"{impl.__name__}.run"):\n        pass\n',
    ),
    # A function rebinds the module-level root, or the constant, through `global`.
    "hd_glob": (
        {},
        PATCH + "import products.{p}.backend.logic as mod\n\n\n"
        "def swap(value):\n    global mod\n    mod = value\n\n\n"
        'def check():\n    with patch(f"{mod.__name__}.run"):\n        pass\n',
    ),
    "hd_globc": (
        {},
        PATCH + "from products.{p}.backend import logic\n\nMODULE = logic.__name__\n\n\n"
        "def swap(value):\n    global MODULE\n    MODULE = value\n\n\n"
        'def check():\n    with patch(f"{MODULE}.run"):\n        pass\n',
    ),
    # The imported module binds its own `__name__`, at module level or through `global`, and a
    # class body binds its own `__module__`: neither is the path the file names.
    "hd_modn": (
        {"backend/renamed.py": '__name__ = "elsewhere"\n\n\ndef run():\n    return 1\n'},
        PATCH + "from products.{p}.backend import renamed\n\n\n"
        'def check():\n    with patch(f"{renamed.__name__}.run"):\n        pass\n',
    ),
    "hd_modg": (
        {
            "backend/renamed.py": (
                'def rename():\n    global __name__\n    __name__ = "elsewhere"\n\n\ndef run():\n    return 1\n'
            )
        },
        PATCH + "from products.{p}.backend import renamed\n\n\n"
        'def check():\n    with patch(f"{renamed.__name__}.run"):\n        pass\n',
    ),
    "hd_clsm": (
        {"backend/moved.py": 'class Thing:\n    __module__ = "elsewhere"\n'},
        PATCH + "from products.{p}.backend.moved import Thing\n\n\n"
        'def check():\n    with patch(f"{Thing.__module__}.run"):\n        pass\n',
    ),
    # The imported module's `__name__` comes from a star import whose `__all__` lists it, or is
    # changed by an augmented assignment.
    "hd_modst": (
        {
            "backend/names.py": '__all__ = ["__name__"]\n__name__ = "elsewhere"\n',
            "backend/renamed.py": "from products.{p}.backend.names import *\n\n\ndef run():\n    return 1\n",
        },
        PATCH + "from products.{p}.backend import renamed\n\n\n"
        'def check():\n    with patch(f"{renamed.__name__}.run"):\n        pass\n',
    ),
    "hd_moda": (
        {"backend/renamed.py": '__name__ += ".elsewhere"\n\n\ndef run():\n    return 1\n'},
        PATCH + "from products.{p}.backend import renamed\n\n\n"
        'def check():\n    with patch(f"{renamed.__name__}.run"):\n        pass\n',
    ),
    # A class whose body binds no `__module__`, in a module that binds its own `__name__`: Python
    # sets `__module__` from that name when it creates the class.
    "hd_clsmn": (
        {"backend/moved.py": '__name__ = "elsewhere"\n\n\nclass Thing:\n    pass\n'},
        PATCH + "from products.{p}.backend.moved import Thing\n\n\n"
        'def check():\n    with patch(f"{Thing.__module__}.run"):\n        pass\n',
    ),
}
READ = ["hd_name", "hd_alias", "hd_const", "hd_cls", "hd_own", "hd_tail", "hd_dict", "hd_ifx"]
UNREAD = [p for p in SHAPES if p not in READ]


@pytest.fixture(scope="module")
def heads(tmp_path_factory: pytest.TempPathFactory) -> tuple[dict[str, Any], list[Edge]]:
    return answer_of(tmp_path_factory.mktemp("heads"), SHAPES)


def dotted_surfaces(edges: list[Edge], p: str) -> set[str]:
    path = f"{CORE}/{p}.py"
    return {edge.surface for edge in edges if edge.kind == "dotted-path" and edge.site.path == path}


@pytest.mark.parametrize("p", READ)
def test_a_head_the_link_can_read_is_no_unknown(heads: tuple[dict[str, Any], list[Edge]], p: str) -> None:
    _, edges = heads
    assert unresolved_loads(edges, p) == []


@pytest.mark.parametrize("p", UNREAD)
def test_a_head_that_only_looks_readable_stays_unresolved(heads: tuple[dict[str, Any], list[Edge]], p: str) -> None:
    _, edges = heads
    assert len(unresolved_loads(edges, p)) == 1


@pytest.mark.parametrize(
    ("p", "surfaces"),
    [
        ("hd_name", {"products.hd_name.backend.logic.run", "products.hd_name.backend.logic.Thing"}),
        ("hd_alias", {"products.hd_alias.backend.logic.run"}),
        ("hd_const", {"products.hd_const.backend.logic.run"}),
        ("hd_cls", {"products.hd_cls.backend.logic.run"}),
        ("hd_own", {"posthog.channels.hd_own.helper"}),
        ("hd_tail", {"products.hd_tail.backend.logic"}),
        ("hd_pkg", {"products.hd_pkg.backend.jobs"}),
        ("hd_dict", set()),
        ("hd_ifx", set()),
        ("hd_par", set()),
        ("hd_twice", set()),
        ("hd_ghost", set()),
        ("hd_fn", set()),
        ("hd_extm", set()),
    ],
)
def test_a_read_head_is_the_dotted_path_to_its_target(
    heads: tuple[dict[str, Any], list[Edge]], p: str, surfaces: set[str]
) -> None:
    _, edges = heads
    assert dotted_surfaces(edges, p) == surfaces


@pytest.mark.parametrize("p", ["hd_name", "hd_const", "hd_cls", "hd_own", "hd_tail"])
def test_a_read_path_is_a_runtime_pair_and_no_pair_of_the_tach_map(
    heads: tuple[dict[str, Any], list[Edge]], p: str
) -> None:
    """The map stays tach's (D197): tach reads no f-string, so a read value is a runtime pair only."""
    _, edges = heads
    read = [edge for edge in edges if edge.kind == "dotted-path" and edge.site.path == f"{CORE}/{p}.py"]
    assert read
    assert all(edge.attr("literal") == "head" for edge in read)
    assert all(TachMap.runs(edge) and not TachMap.counts(edge) for edge in read)
