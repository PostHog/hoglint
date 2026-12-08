"""The native engine over small repos, read from the tables `hoglint.native.parity` dumps."""

from __future__ import annotations

import gc
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hoglint.model import Graph
from hoglint.native.parity import Dump, read_lines

from native.require import native_module

# Two core modules whose labels are equal for everything the rule reads, so the native engine
# judges them as one group; each has its own owners.
OWNERS_REPO = {
    "hoglint.toml": """
schema = 1

[discovery]
source_roots = ["."]
first_party = ["core", "products"]

[fields]
package = { type = "id" }
tier = { type = "enum", values = ["core", "product"] }
owners = { type = "set" }

[roles]
owner = "owners"

[[assign]]
match = "products/{product}/**"
set = { package = "{product}", tier = "product" }

[[assign]]
match = "core/**"
set = { package = "core", tier = "core" }

[[assign]]
match = "core/a.py"
set = { owners = "team-a" }

[[assign]]
match = "core/b.py"
set = { owners = "team-b" }

[rules.core-to-product]
primitive = "edge"
kinds = ["import"]
from = "src.tier == 'core'"
deny = "dst.tier == 'product'"
identity = "package-pair"
ledger = false
""",
    "core/__init__.py": "",
    "core/a.py": "from products.billing.models import Invoice\n",
    "core/b.py": "from products.billing.logic import charge\n",
    "products/__init__.py": "",
    "products/billing/__init__.py": "",
    "products/billing/logic.py": "def charge():\n    pass\n",
    "products/billing/models.py": "class Invoice:\n    pass\n",
}


# One presentation module whose classes and function differ only in their bases: an export that
# decides by class must keep them apart when the native engine classes destinations.
ADAPTER_REPO = {
    "hoglint.toml": """
schema = 1

[discovery]
source_roots = ["."]
first_party = ["core", "products"]

[fields]
package = { type = "id" }
tier = { type = "enum", values = ["core", "product"] }

[[assign]]
match = "products/{product}/**"
set = { package = "{product}", tier = "product" }

[[assign]]
match = "core/**"
set = { package = "core", tier = "core" }

[shapes.adapter]
allow = ["class"]

[exports.adapter]
within = "products/{product}"
paths = ["presentation/**"]
subclass_of = ["products.billing.presentation.mixins.BillingMixin"]
shape = "adapter"

[rules.public-surface]
primitive = "entrypoint"
kinds = ["import"]
select = "src.package != dst.package and dst.tier == 'product'"
identity = ["dst.symbol"]
ledger = false
""",
    "core/__init__.py": "",
    "core/views.py": "from products.billing.presentation.views import InvoiceViewSet, Plain, render\n",
    "products/__init__.py": "",
    "products/billing/__init__.py": "",
    "products/billing/presentation/__init__.py": "",
    "products/billing/presentation/mixins.py": "class BillingMixin:\n    pass\n",
    "products/billing/presentation/views.py": (
        "from products.billing.presentation.mixins import BillingMixin\n\n\n"
        "class InvoiceViewSet(BillingMixin):\n    pass\n\n\n"
        "class Plain:\n    pass\n\n\n"
        "def render():\n    pass\n"
    ),
}


def write_repo(repo: Path, sources: dict[str, str]) -> None:
    """A git repo that holds `sources`, staged."""
    for path, text in sources.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)


def dump_repo(
    tmp_path: Path, sources: dict[str, str], monkeypatch: pytest.MonkeyPatch, unreadable: tuple[str, ...] = ()
) -> Path:
    """The native engine's tables of a repo of `sources`, with the files `unreadable` names unreadable."""
    native_module()
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    repo = tmp_path / "repo"
    write_repo(repo, sources)
    for path in unreadable:
        (repo / path).chmod(0)
        if os.access(repo / path, os.R_OK):
            pytest.skip("this user reads files whatever their mode (root)")
    out = tmp_path / "native"
    work = tmp_path / "work-native"
    work.mkdir()
    try:
        Dump(repo, out, work).run()
    finally:
        gc.enable()
        for path in unreadable:
            (repo / path).chmod(0o644)
    return out


def test_grouped_findings_take_owners_and_subjects_from_their_own_edge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = dump_repo(tmp_path, OWNERS_REPO, monkeypatch)
    findings = read_lines(out / "findings.jsonl")
    owners = {row[3][1]: (row[5], row[7]) for row in findings}
    assert owners == {
        "core.a": (["team-a"], ["core.a", "products.billing.models"]),
        "core.b": (["team-b"], ["core.b", "products.billing.logic"]),
    }


def test_a_source_the_engine_cannot_read_is_an_incomplete_item(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = dump_repo(tmp_path, OWNERS_REPO, monkeypatch, unreadable=("core/a.py",))
    reason = "core/a.py could not be read, so its facts are missing"
    assert ["source:unreadable", "core/a.py", reason, [], "extractor", "unreadable"] in read_lines(
        out / "incomplete.jsonl"
    )


def test_an_export_that_decides_by_class_keeps_the_classes_of_one_module_apart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = dump_repo(tmp_path, ADAPTER_REPO, monkeypatch)
    flagged = [row[1] for row in read_lines(out / "findings.jsonl") if row[0] == "public-surface"]
    assert sorted(flagged) == [
        ["products.billing.presentation.views.Plain"],
        ["products.billing.presentation.views.render"],
    ]


# Two core modules import a product name that resolves and one that does not, with equal labels,
# so each pair is one group: a grouped finding keeps the flags its judgment sets.
BLOCK_REPO = {
    **OWNERS_REPO,
    "hoglint.toml": OWNERS_REPO["hoglint.toml"].replace(
        "[rules.core-to-product]",
        """[rules.core-imports]
primitive = "edge"
kinds = ["import"]
from = "src.tier == 'core'"
identity = ["src.module", "edge.surface"]
growth_key = ["edge.surface"]
on_unresolved = "block"

[rules.core-to-product]""",
    ),
    "core/a.py": "from products.billing.models import Invoice\nfrom products.billing.gone import Lost\n",
    "core/b.py": "from products.billing.logic import charge\nfrom products.billing.gone import Lost\n",
}


def test_grouped_findings_keep_the_flags_their_judgment_sets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = dump_repo(tmp_path, BLOCK_REPO, monkeypatch)
    flags = {
        (row[1][0], row[1][1]): (row[8], row[9])
        for row in read_lines(out / "findings.jsonl")
        if row[0] == "core-imports"
    }
    assert flags == {
        ("core.a", "products.billing.models.Invoice"): (True, False),
        ("core.b", "products.billing.logic.charge"): (True, False),
        ("core.a", "products.billing.gone.Lost"): (False, True),
        ("core.b", "products.billing.gone.Lost"): (False, True),
    }


NAMESPACE_CONFIG = """
schema = 1

[discovery]
source_roots = ["."]
first_party = ["core", "products", "tools"]

[fields]
package = { type = "id", required_on = ["**"] }
zone = { type = "zone" }

[[assign]]
match = "products/{product}/**"
set = { package = "{product}" }

[[assign]]
match = "core/**"
set = { package = "core" }

[[assign]]
match = "tools/{name}/**"
set = { package = "tools-{name}" }

[[assign]]
match = "tools/*"
set = { package = "tools" }

[zones]
within = "products/{product}"
default = "internal"
backend = { paths = ["backend/**"] }
facade = { parent = "backend", paths = ["backend/facade/**"] }
data-api = { parent = "facade", paths = ["backend/facade/api*.py"] }
presentation = { parent = "backend", paths = ["backend/presentation/**"] }

[rules.into]
primitive = "edge"
kinds = ["import"]
select = "src.module == 'core.user'"
deny = "dst.zone == 'presentation' or dst.zone in ['facade', 'data-api'] or dst.package == 'tools-hogli'"
identity = ["dst.module", "dst.zone", "dst.package"]
ledger = false
"""
NAMESPACE_REPO = {
    "hoglint.toml": NAMESPACE_CONFIG,
    "core/__init__.py": "",
    "core/user.py": (
        "from products.shop.backend import presentation\n"
        "from products.shop.backend import facade\n"
        "from tools import hogli\n"
    ),
    "products/__init__.py": "",
    "products/shop/__init__.py": "",
    "products/shop/backend/__init__.py": "",
    "products/shop/backend/presentation/views.py": "",
    "products/shop/backend/facade/api.py": "",
    "products/shop/backend/facade/logic.py": "",
    "tools/hogli/main.py": "",
}


# A directory without `__init__.py` reads the labels a file directly inside it reads from path
# rules, so a glob written for files (`X/**`) holds for the directory `X`. Where the files inside
# disagree, the directory's field is unknown.
def test_a_namespace_directory_reads_the_labels_of_a_file_inside_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = dump_repo(tmp_path, NAMESPACE_REPO, monkeypatch)
    assert sorted(row[1] for row in read_lines(out / "findings.jsonl")) == [
        ["products.shop.backend.facade", "?", "shop"],
        ["products.shop.backend.presentation", "presentation", "shop"],
        ["tools.hogli", "-", "tools-hogli"],
    ]


HANDED_CONFIG = """
schema = 1

[discovery]
source_roots = [".", "src"]
first_party = ["core", "products"]

[fields]
zone = { type = "zone", required_on = ["**"] }

[zones]
within = "products/{product}"
default = "internal"
# Each case lays only the wiring files it reads: the others match no file on purpose.
wiring = { paths = ["backend/temporal/**", "backend/mixed/jobs.py"], expected = false }

[shapes.loose]
allow = ["class", "function"]

[exports.facade]
within = "products/{product}"
paths = ["backend/facade/**"]
shape = "loose"

[rules.logic]
primitive = "edge"
kinds = ["declares"]
from = "src.handout_zones in ['wiring']"
identity = ["dst.symbol"]
ledger = false
"""
BODY = "\n\n\ndef build() -> int:\n    return 1\n"
RUN = "def run() -> None:\n    pass\n"
BUILD_FOUND = ["products.shop.backend.facade.hooks.build"]
BUILD_INCOMPLETE = ["products.shop.backend.facade.hooks|declares|products.shop.backend.facade.hooks.build"]
GETATTR_FOUND = "products.shop.backend.facade.hooks.__getattr__"
GETATTR_INCOMPLETE = "products.shop.backend.facade.hooks|declares|products.shop.backend.facade.hooks.__getattr__"
LAZY_RUN = '_LAZY = {{"run": "{module}"}}\n\n\ndef __getattr__(name):\n    raise AttributeError(name)\n'
LAZY_TWO = (
    '_LAZY = {{"run": "{module}", "other": "{other}"}}\n\n\ndef __getattr__(name):\n    raise AttributeError(name)\n'
)
# The packages above the facade module the handed tests read.
SHOP = {
    "products/__init__.py": "",
    "products/shop/__init__.py": "",
    "products/shop/backend/__init__.py": "",
    "products/shop/backend/facade/__init__.py": "",
}
# (the import a facade module hands a name out by, the name, the files it reads, its findings, its
# incomplete items). A member whose zone cannot be told makes the module's hand-out zones unknown. A
# directory without `__init__.py` has the zone a file directly inside it reads; a first-party name
# that no module and no such directory answers for has none that can be told.
HANDED_CASES = {
    "a member in a known zone": (
        "from products.shop.backend.temporal.jobs import run",
        "run",
        {"products/shop/backend/temporal/__init__.py": "", "products/shop/backend/temporal/jobs.py": RUN},
        BUILD_FOUND,
        [],
    ),
    "a member whose zone is unknown": ("from core.jobs import run", "run", {}, [], BUILD_INCOMPLETE),
    "a namespace directory in a known zone": (
        "from products.shop.backend import temporal",
        "temporal",
        {"products/shop/backend/temporal/jobs.py": RUN},
        BUILD_FOUND,
        [],
    ),
    "a namespace directory inside a namespace directory": (
        "from products.shop.backend.temporal import flows",
        "flows",
        {"products/shop/backend/temporal/flows/run.py": RUN},
        BUILD_FOUND,
        [],
    ),
    "a namespace directory outside the zone": (
        "from products.shop.backend import plain",
        "plain",
        {"products/shop/backend/plain/run.py": RUN},
        [],
        [],
    ),
    "a namespace directory whose files disagree on zone": (
        "from products.shop.backend import mixed",
        "mixed",
        {"products/shop/backend/mixed/jobs.py": RUN, "products/shop/backend/mixed/other.py": RUN},
        [],
        BUILD_INCOMPLETE,
    ),
    "an unresolved first-party name": ("from products.shop.backend.gone import run", "run", {}, [], BUILD_INCOMPLETE),
    "a directory two source roots place apart": (
        "from products.shop.backend import temporal",
        "temporal",
        {"products/shop/backend/temporal/jobs.py": RUN, "src/products/shop/backend/temporal/other.py": RUN},
        [],
        BUILD_INCOMPLETE,
    ),
    "a lazy member in a known zone": (
        LAZY_RUN.format(module="products.shop.backend.temporal.jobs"),
        "run",
        {"products/shop/backend/temporal/jobs.py": RUN},
        [GETATTR_FOUND, *BUILD_FOUND],
        [],
    ),
    "a lazy member outside the zone": (
        LAZY_RUN.format(module="products.shop.backend.logic"),
        "run",
        {"products/shop/backend/logic.py": RUN},
        [],
        [],
    ),
    "a module imported under a listed name": (
        "import products.shop.backend.temporal.jobs as run",
        "run",
        {"products/shop/backend/temporal/jobs.py": RUN},
        BUILD_FOUND,
        [],
    ),
    "a module imported under a name that is not listed": (
        "import products.shop.backend.temporal.jobs as run",
        "build",
        {"products/shop/backend/temporal/jobs.py": RUN},
        [],
        [],
    ),
    "a relative import above the top package": ("from ...... import gone", "gone", {}, [], BUILD_INCOMPLETE),
    "a star import above the top package": ("from ...... import *", "gone", {}, [], BUILD_INCOMPLETE),
    "a lazy member whose module does not exist": (
        LAZY_RUN.format(module="products.shop.backend.gone"),
        "run",
        {},
        [],
        [GETATTR_INCOMPLETE, *BUILD_INCOMPLETE],
    ),
    "a lazy member from a third-party module": (
        LAZY_TWO.format(module="json", other="products.shop.backend.temporal.jobs"),
        "run",
        {"products/shop/backend/temporal/jobs.py": RUN.replace("run", "other")},
        [GETATTR_FOUND, *BUILD_FOUND],
        [],
    ),
    "a lazy member from a dotted third-party module": (LAZY_RUN.format(module="json.decoder"), "run", {}, [], []),
    "a module-level dict of names in a module with a lazy hook": (
        LAZY_RUN.format(module="runNow"),
        "build",
        {},
        [],
        [],
    ),
    "a module-level dict of text in a module with a lazy hook": (
        LAZY_RUN.format(module="Run the job"),
        "build",
        {},
        [],
        [],
    ),
    "a relative lazy member in a known zone": (
        LAZY_RUN.format(module="..temporal.jobs"),
        "run",
        {"products/shop/backend/temporal/jobs.py": RUN},
        [GETATTR_FOUND, *BUILD_FOUND],
        [],
    ),
    "a relative lazy member whose module does not exist": (
        LAZY_TWO.format(module="..temporal.gone", other="products.shop.backend.logic"),
        "run",
        {"products/shop/backend/logic.py": RUN},
        [],
        [GETATTR_INCOMPLETE, *BUILD_INCOMPLETE],
    ),
    "a relative value in a dict of text in a module with a lazy hook": (
        LAZY_RUN.format(module=".txt"),
        "build",
        {},
        [],
        [],
    ),
    "a relative import that resolves": (
        "from ..temporal.jobs import run",
        "run",
        {"products/shop/backend/temporal/jobs.py": RUN},
        BUILD_FOUND,
        [],
    ),
}


@pytest.mark.parametrize("case", HANDED_CASES)
def test_a_handed_member_whose_zone_is_unknown_makes_the_handout_zones_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    line, name, files, found, incomplete = HANDED_CASES[case]
    repo = {
        "hoglint.toml": HANDED_CONFIG,
        "core/__init__.py": "",
        "core/jobs.py": RUN,
        **SHOP,
        "products/shop/backend/facade/hooks.py": f"{line}\n\n__all__ = ['{name}']" + BODY,
        **files,
    }
    out = dump_repo(tmp_path, repo, monkeypatch)
    assert [row[1] for row in read_lines(out / "findings.jsonl")] == [[symbol] for symbol in found]
    assert [row[1] for row in read_lines(out / "incomplete.jsonl")] == incomplete


# A module `__getattr__` (PEP 562) with one `if` on its parameter, then more of its body.
GETATTR_GUARD = "def __getattr__(name):\n    if {test}:\n        {body}\n    {after}\n"
IMPORT_RUN = "from products.shop.backend.temporal.jobs import run\n    return run"
HANDING_IMPORTS = {
    "a module under a listed name": (
        "import products.shop.backend.temporal.jobs as jobs\n"
        "import products.shop.backend.temporal.jobs as hidden\n"
        "import products.shop.backend.temporal.jobs\n\n"
        "__all__ = ['jobs', 'build']",
        ["jobs"],
        ["hidden"],
    ),
    "a relative import above the top package": ("from ...... import gone\n\n__all__ = ['gone', 'build']", ["gone"], []),
    "a lazy name whose module does not exist": (
        LAZY_RUN.format(module="products.shop.backend.gone") + "\n__all__ = ['run', 'build']",
        ["run"],
        [],
    ),
    "a relative lazy name": (LAZY_RUN.format(module="..temporal.jobs") + "\n__all__ = ['run', 'build']", ["run"], []),
    "a relative lazy name whose module does not exist": (
        LAZY_TWO.format(module="..temporal.gone", other="products.shop.backend.temporal.jobs")
        + "\n__all__ = ['run', 'build']",
        ["other", "run"],
        [],
    ),
    "a name a module __getattr__ imports after a guard on it": (
        GETATTR_GUARD.format(test='name != "run"', body="raise AttributeError(name)", after=IMPORT_RUN),
        ["run"],
        [],
    ),
    "a name a module __getattr__ imports inside an if on it": (
        GETATTR_GUARD.format(test='name == "run"', body=IMPORT_RUN, after="raise AttributeError(name)")
        + "\n__all__ = ['run', 'build']",
        ["run"],
        [],
    ),
    "a name a module __getattr__ imports with no if on it": (
        "def __getattr__(name):\n    " + IMPORT_RUN + "\n",
        [],
        [],
    ),
    "a name a module __getattr__ imports after an if that serves it": (
        GETATTR_GUARD.format(test='name == "run"', body="return None", after=IMPORT_RUN),
        [],
        [],
    ),
    "a name a module __getattr__ imports under another name": (
        GETATTR_GUARD.format(
            test='name != "start"',
            body="raise AttributeError(name)",
            after="from products.shop.backend.temporal.jobs import run as start\n    return start",
        ),
        [],
        [],
    ),
    "a name a module __getattr__ finds by `in`": (
        GETATTR_GUARD.format(test='name not in ("run",)', body="raise AttributeError(name)", after=IMPORT_RUN),
        [],
        [],
    ),
    "a star import of a listed name": (
        "from products.shop.backend.temporal.jobs import *\n\n__all__ = ['run', 'build']",
        ["run"],
        [],
    ),
    "a star import of a name that is not listed": (
        "from products.shop.backend.temporal.jobs import *\n\n__all__ = ['build']",
        [],
        ["run"],
    ),
}
HOOKS = "products/shop/backend/facade/hooks.py"
JOBS = "products/shop/backend/temporal/jobs.py"


def checked_graph(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str]) -> Graph:
    """The native graph of a repo of the handed config, the shop packages and `files`."""
    native_module()
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    root = tmp_path / "repo"
    write_repo(root, {"hoglint.toml": HANDED_CONFIG, **SHOP, **files})
    (tmp_path / "work").mkdir()
    try:
        graph, _, _, _ = Dump(root, tmp_path / "out", tmp_path / "work").check()
    finally:
        gc.enable()
    return graph


@pytest.mark.parametrize("case", HANDING_IMPORTS)
def test_the_hand_out_set_holds_every_name_a_handed_import_binds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    text, handed, kept = HANDING_IMPORTS[case]
    graph = checked_graph(tmp_path, monkeypatch, {HOOKS: text + BODY, JOBS: RUN})
    found = graph.hand_outs["products.shop.backend.facade.hooks"]
    assert (sorted(found.handed), sorted(found.kept), found.unread) == (handed, kept, False)


# The edge kinds that bind a name an export module hands out.
HAND_OUT_KINDS = ("import", "rebind")
# (files, the names the facade module hands out): every name an export module hands out has a
# module-scope edge that binds it, so each reader of what it hands out reads the same edges.
HAND_OUT_EDGE_CASES = {
    **{case: ({HOOKS: text + BODY, JOBS: RUN}, handed) for case, (text, handed, _) in HANDING_IMPORTS.items()},
    "a star import of a module that star-imports": (
        {
            HOOKS: "from products.shop.backend.temporal.again import *\n",
            "products/shop/backend/temporal/again.py": "from .jobs import *\n",
            JOBS: RUN,
        },
        ["run"],
    ),
    "a star import of a module with a __future__ import": (
        {HOOKS: "from ..temporal.jobs import *\n", JOBS: "from __future__ import annotations\n\n" + RUN},
        ["run"],
    ),
    "a star import of a module whose __all__ cannot be read": (
        {HOOKS: "from ..temporal.jobs import *\n", JOBS: "__all__ = sorted(NAMES)\n\n" + RUN},
        ["*"],
    ),
    "a star import of two modules that star-import each other": (
        {
            HOOKS: "from ..temporal.jobs import *\n",
            "products/shop/backend/temporal/again.py": "from .jobs import *\n\nLIMIT = 3\n",
            JOBS: "from .again import *\n\n" + RUN,
        },
        ["LIMIT", "run"],
    ),
    "a function assigned to a new name": (
        {HOOKS: "from ..temporal import jobs\n\nstart = jobs.run\n", JOBS: RUN},
        ["start"],
    ),
}


@pytest.mark.parametrize("case", HAND_OUT_EDGE_CASES)
def test_every_name_an_export_module_hands_out_has_an_edge_that_binds_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    files, handed = HAND_OUT_EDGE_CASES[case]
    graph = checked_graph(tmp_path, monkeypatch, files)
    assert sorted(graph.hand_outs["products.shop.backend.facade.hooks"].handed) == handed
    for module, found in graph.hand_outs.items():
        bound = {
            edge.attr("binds")
            for edge in graph.edges
            if edge.kind in HAND_OUT_KINDS and edge.site.module == module and edge.site.scope in ("<module>", "")
        }
        assert found.handed <= bound, module


HOOK = "\n\ndef __getattr__(name):\n    raise AttributeError(name)\n"


def import_edges(out: Path, path: str) -> list[list[Any]]:
    """(surface, line, resolution, targets) of each import edge sited in `path`, in graph order."""
    return [
        [row[6], row[4], row[8], row[7]]
        for row in read_lines(out / "edges.jsonl")
        if row[0] == "import" and row[1] == path
    ]


# A later dict takes a lazy name only when its entry resolves, so the edge sits at the dict whose
# entry the name is read from.
def test_a_lazy_edge_sits_at_the_dict_whose_entry_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hooks = '_A = {"run": "products.shop.backend.temporal.jobs"}\n_B = {"run": "Run it"}\n' + HOOK
    repo = {"hoglint.toml": HANDED_CONFIG, **SHOP, HOOKS: hooks, "products/shop/backend/temporal/jobs.py": RUN}
    out = dump_repo(tmp_path, repo, monkeypatch)
    assert import_edges(out, HOOKS) == [
        ["products.shop.backend.temporal.jobs.run", 1, "resolved", ["products.shop.backend.temporal.jobs.run"]]
    ]


# A lazy name that a third-party module answers for is a third-party name, as its import is.
def test_a_lazy_name_from_a_third_party_module_reads_as_its_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = "products/shop/backend/plain.py"
    repo = {
        "hoglint.toml": HANDED_CONFIG,
        **SHOP,
        HOOKS: LAZY_TWO.format(module="json", other="products.shop.backend.temporal.jobs"),
        plain: "from json import run\n",
        "products/shop/backend/temporal/jobs.py": RUN,
    }
    out = dump_repo(tmp_path, repo, monkeypatch)
    [imported] = import_edges(out, plain)
    lazy = [row for row in import_edges(out, HOOKS) if row[0] == imported[0]]
    assert [row[2:] for row in lazy] == [imported[2:]] == [["external", ["json.run"]]]
