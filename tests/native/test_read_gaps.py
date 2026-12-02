"""The import forms that reach code past what an import names (D131): each is an edge to the object
it reaches, from the module that reads it, so every rule that reads edges sees it. A form whose
object cannot be told is an unresolved edge, never no edge.

- an attribute chain read through a module alias: a submodule reached through a parent package,
  or a name the module re-exports from elsewhere, is a `reference` edge (a name the module
  defines is its import's use);
- `getattr(<module>, "name")` and `getattr(importlib.import_module("m"), "name")`, read as
  `<module>.name` and `m.name`;
- a star import of a first-party module: one `import` edge per name it binds, a name the
  importing module binds itself left out; an unreadable set of names is one unresolved edge;
- a loader fed a setting by name (the Django pack): `import_string(settings.X)`, under an import
  alias too, is a `dotted-path` edge to what the one literal `X` is bound to, else unresolved
  (`tests/model_repo`, case `RF05`, has it next to the rules).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hoglint.native.parity import read_lines

from native.test_parity import dump_repo

CONFIG = """
schema = 1

[discovery]
source_roots = ["."]
first_party = ["core", "products"]

[fields]
package = { type = "id" }

[[assign]]
match = "products/{product}/**"
set = { package = "{product}" }

[[assign]]
match = "core/**"
set = { package = "core" }
"""
BASE = {
    "hoglint.toml": CONFIG,
    "core/__init__.py": "",
    "core/relay.py": "from products.shop.backend.logic.charges import charge\n\n\ndef own():\n    pass\n",
    "core/computed_all.py": 'def names():\n    return ["total"]\n\n\n__all__ = names()\n\n\ndef total():\n    pass\n',
    "products/__init__.py": "",
    "products/shop/__init__.py": "",
    "products/shop/backend/__init__.py": "",
    "products/shop/backend/logic/__init__.py": "",
    "products/shop/backend/logic/charges.py": "def charge():\n    pass\n",
    "products/shop/backend/facade/__init__.py": "",
    "products/shop/backend/facade/api.py": "from products.shop.backend.logic.charges import charge as charge\n",
}
USE = "core/use.py"
CHARGE = "products.shop.backend.logic.charges.charge"
# (the use file's text, the edges it leaves past those of its plain imports: (kind, surface,
# targets, resolution))
CASES = {
    "a submodule's name through a parent package": (
        "import products.shop.backend.facade.api\n\n\ndef f():\n    return products.shop.backend.logic.charges.charge()\n",
        [("reference", CHARGE, [CHARGE], "resolved")],
    ),
    "a submodule's name through a package imported by name": (
        "from products.shop.backend import logic\n\n\ndef f():\n    return logic.charges.charge()\n",
        [("reference", CHARGE, [CHARGE], "resolved")],
    ),
    "a submodule's name read at module level": (
        "from products.shop.backend import logic\n\nf = logic.charges.charge\n",
        [("reference", CHARGE, [CHARGE], "resolved")],
    ),
    "a re-exported name through a module alias": (
        "import core.relay as relay\n\n\ndef f():\n    return relay.charge()\n",
        [("reference", "core.relay.charge", [CHARGE], "resolved")],
    ),
    "a re-exported name through a literal getattr": (
        'from core import relay\n\n\ndef f():\n    return getattr(relay, "charge")()\n',
        [("reference", "core.relay.charge", [CHARGE], "resolved")],
    ),
    "a re-exported name off a literal loader, by getattr": (
        'import importlib\n\n\ndef f():\n    return getattr(importlib.import_module("core.relay"), "charge")()\n',
        [("dotted-path", "core.relay.charge", [CHARGE], "resolved")],
    ),
    "a re-exported name off a literal loader, by attribute": (
        'import importlib\n\n\ndef f():\n    return importlib.import_module("core.relay").charge()\n',
        [("dotted-path", "core.relay.charge", [CHARGE], "resolved")],
    ),
    "a re-exported name off an aliased literal loader": (
        'from importlib import import_module as load\n\n\ndef f():\n    return load("core.relay").charge()\n',
        [("dotted-path", "core.relay.charge", [CHARGE], "resolved")],
    ),
    "a re-exported name through a module alias, its home imported only for type checking": (
        "from typing import TYPE_CHECKING\n\nimport core.relay as relay\n\nif TYPE_CHECKING:\n"
        "    from products.shop.backend.logic import charges\n\n\ndef f():\n    return relay.charge()\n",
        [("reference", "core.relay.charge", [CHARGE], "resolved")],
    ),
    "a re-exported name through a module alias, its home imported in another function": (
        "import core.relay as relay\n\n\ndef g():\n    from products.shop.backend.logic import charges\n\n"
        "    return charges.charge()\n\n\ndef f():\n    return relay.charge()\n",
        [("reference", "core.relay.charge", [CHARGE], "resolved")],
    ),
    "a star import of a re-export": (
        "from core.relay import *\n",
        [
            ("import", "core.relay.charge", [CHARGE], "resolved"),
            ("import", "core.relay.own", ["core.relay.own"], "resolved"),
        ],
    ),
    "a star import whose names cannot be read": (
        "from core.computed_all import *\n",
        [("import", "core.computed_all.*", [], "unresolved")],
    ),
    # Clean neighbours.
    "the module's own name through its alias": (
        "import core.relay as relay\n\n\ndef f():\n    return relay.own()\n",
        [],
    ),
    "the module's own name through its import of the parent package": (
        "import products.shop.backend.logic.charges\n\n\ndef f():\n    return products.shop.backend.logic.charges.charge()\n",
        [],
    ),
    "a re-exported name through a module alias, its home imported at module level": (
        "import core.relay as relay\nfrom products.shop.backend.logic import charges\n\n\n"
        "def f():\n    return relay.charge()\n",
        [],
    ),
    "a re-exported name through a module alias, its home imported in the same function": (
        "import core.relay as relay\n\n\ndef f():\n    from products.shop.backend.logic import charges\n\n"
        "    return relay.charge()\n",
        [],
    ),
    "a name the module does not bind": (
        "import core.relay as relay\n\n\ndef f():\n    return relay.missing()\n",
        [],
    ),
    "a star-bound name the module binds again": (
        "from core.relay import *\n\n\ndef charge():\n    pass\n",
        [("import", "core.relay.own", ["core.relay.own"], "resolved")],
    ),
    "a third-party star import": (
        "from os.path import *\n",
        [],
    ),
}


def read_edges(out: Path) -> list[tuple[str, str, list[str], str]]:
    rows = read_lines(out / "edges.jsonl")
    found = []
    for row in rows:
        if row[1] != USE or row[0] not in ("import", "reference", "dotted-path"):
            continue
        attrs = dict(row[15])
        # A plain import's own edge (not one a star binds) is no part of these cases.
        if row[0] == "import" and attrs.get("star") != "1":
            continue
        # The string a loader takes names the module it loads, as before.
        if row[0] == "dotted-path" and row[6] == "core.relay":
            continue
        found.append((row[0], row[6], row[7], row[8]))
    return found


@pytest.mark.parametrize("case", CASES)
def test_a_read_past_an_import_is_an_edge_to_what_it_reaches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    text, expected = CASES[case]
    out = dump_repo(tmp_path, {**BASE, USE: text}, monkeypatch)
    assert sorted(read_edges(out)) == sorted(expected)


DJANGO_CONFIG = """
schema = 1
extends = ["hoglint:django"]

[discovery]
source_roots = ["."]
first_party = ["core", "products", "proj"]

[django]
settings = ["proj.settings"]
"""
SETTINGS = "proj/settings.py"
HANDLER = "products.shop.backend.logic.charges.charge"
LOAD_HANDLER = (
    "from django.conf import settings\nfrom django.utils.module_loading import import_string\n\n\n"
    "def f():\n    return import_string(settings.HANDLER)()\n"
)
RESOLVED = [("dotted-path", HANDLER, [CHARGE], "resolved")]
UNRESOLVED = [("dotted-path", "settings.HANDLER", [], "unresolved")]
# (the settings module's text, the use file's text, the setting-fed edges of the use file:
# (kind, surface, targets, resolution))
SETTING_CASES = {
    "a setting bound to one literal": (f'HANDLER = "{HANDLER}"\n', LOAD_HANDLER, RESOLVED),
    "a setting bound to one literal with an annotation": (f'HANDLER: str = "{HANDLER}"\n', LOAD_HANDLER, RESOLVED),
    "a setting bound twice, once with an annotation": (
        f'HANDLER: str = "{HANDLER}"\nHANDLER = "core.relay.own"\n',
        LOAD_HANDLER,
        UNRESOLVED,
    ),
    "a setting rebound by unpacking": (
        f'HANDLER = "{HANDLER}"\nHANDLER, OTHER = choose()\n',
        LOAD_HANDLER,
        UNRESOLVED,
    ),
    "a setting rebound by a starred unpacking": (
        f'HANDLER = "{HANDLER}"\nFIRST, *HANDLER = choose()\n',
        LOAD_HANDLER,
        UNRESOLVED,
    ),
    "a setting rebound by a nested unpacking": (
        f'HANDLER = "{HANDLER}"\n(HANDLER, OTHER), LAST = choose()\n',
        LOAD_HANDLER,
        UNRESOLVED,
    ),
    "a setting next to an unpacking that binds other names": (
        f'HANDLER = "{HANDLER}"\nFIRST, *REST = choose()\n',
        LOAD_HANDLER,
        RESOLVED,
    ),
    "an aliased import_string": (
        f'HANDLER = "{HANDLER}"\n',
        "from django.conf import settings\nfrom django.utils.module_loading import import_string as load\n\n\n"
        "def f():\n    return load(settings.HANDLER)()\n",
        RESOLVED,
    ),
    "an aliased import_module": (
        'MODULE = "core.relay"\n',
        "from django.conf import settings\nfrom importlib import import_module as load\n\n\n"
        "def f():\n    return load(settings.MODULE).own()\n",
        [("dotted-path", "core.relay", ["core.relay"], "resolved")],
    ),
    # Clean neighbours: a callee of a loader's name, or under a loader's alias, that is no loader.
    "a local function named import_string": (
        f'HANDLER = "{HANDLER}"\n',
        "from django.conf import settings\n\n\ndef import_string(path):\n    return path\n\n\n"
        "def f():\n    return import_string(settings.HANDLER)\n",
        [],
    ),
    "another function imported as load": (
        f'HANDLER = "{HANDLER}"\n',
        "from django.conf import settings\nfrom os.path import join as load\n\n\n"
        "def f():\n    return load(settings.HANDLER)\n",
        [],
    ),
}


def read_setting_edges(out: Path) -> list[tuple[str, str, list[str], str]]:
    rows = read_lines(out / "edges.jsonl")
    return [
        (row[0], row[6], row[7], row[8])
        for row in rows
        if row[1] == USE and row[0] == "dotted-path" and "setting" in dict(row[15])
    ]


@pytest.mark.parametrize("case", SETTING_CASES)
def test_a_loader_fed_a_setting_is_an_edge_to_what_the_setting_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    settings, text, expected = SETTING_CASES[case]
    tree = {**BASE, "hoglint.toml": DJANGO_CONFIG, "proj/__init__.py": "", SETTINGS: settings, USE: text}
    out = dump_repo(tmp_path, tree, monkeypatch)
    assert sorted(read_setting_edges(out)) == sorted(expected)


# Every other form that binds a name at module level, written for `{name}`. Bound to `HANDLER`
# after its literal, the setting cannot be told; bound to another name, it is a clean neighbour.
BINDING_FORMS = {
    "a for target": "for {name} in choose():\n    pass\n",
    "an async for target": "async def run():\n    global {name}\n    async for {name} in choose():\n        pass\n",
    "a with target": 'with open("x") as {name}:\n    pass\n',
    "an except target": "try:\n    pass\nexcept Exception as {name}:\n    pass\n",
    "a walrus": "if ({name} := choose()):\n    pass\n",
    "an import": "import os as {name}\n",
    "a from-import": "from os import sep as {name}\n",
    "a def": "def {name}():\n    pass\n",
    "a class": "class {name}:\n    pass\n",
    "a global from a function": 'def rebind():\n    global {name}\n    {name} = "core.relay.own"\n',
    "a del": "del {name}\n",
    "a match capture": "match choose():\n    case {name}:\n        pass\n",
    "an augmented assignment": '{name} += ".x"\n',
}


@pytest.mark.parametrize(("form", "name"), [(form, name) for form in BINDING_FORMS for name in ("HANDLER", "OTHER")])
def test_a_setting_bound_by_any_other_form_cannot_be_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, form: str, name: str
) -> None:
    settings = f'HANDLER = "{HANDLER}"\n' + BINDING_FORMS[form].format(name=name)
    tree = {**BASE, "hoglint.toml": DJANGO_CONFIG, "proj/__init__.py": "", SETTINGS: settings, USE: LOAD_HANDLER}
    out = dump_repo(tmp_path, tree, monkeypatch)
    assert read_setting_edges(out) == (UNRESOLVED if name == "HANDLER" else RESOLVED)
