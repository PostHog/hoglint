"""Package cycles and move admission (D151; CASES.md `CY05` to `CY07`): a move admits a cycle row
only when the base reported a cycle row over the same edges, under their old module names.

The base lays these on a copy of the model repository:
- a core module, `posthog/temporal/stock_render/render.py`, that imports larder's facade and that
  larder imports back. Both edges are core edges, which no package-cycle row reports.
- two products, `cellar` and `attic`, that import each other: a reported cycle.
- two more products, `barn` and `shed`, that import each other: a reported cycle too.
The head moves the core module into pantry, so pantry and larder import each other (`CY05`), and
renames `attic` to `loft` (`CY06`). Every edge behind both new cycles existed at the base under the
old names; of the two, only the cycle between cellar and attic was reported there. The head also
renames `shed` to `hut` and adds a new edge of another kind from hut to barn, a witness of its row
after the old import (`CY07`).

Each case runs twice: under the preset's cycle rule, and with `edge.kind` added to its identity, so a
coupling carries the rule's `edge.*` identity values as its row's witnesses do."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from native.require import native_module

from model_repo.harness import copy_tree, stub_site
from model_repo.test_hook_output import FAILING_CLAIMS, compare, git, run, write

RULE = "no-new-package-cycles"
PRESET = "tools/hoglint/presets/posthog.toml"
PACKAGE_PAIR = 'identity   = "package-pair"'
# The cycle rule's identity in each run: the preset's, and one with an `edge.*` column.
IDENTITIES = {
    "package-pair": PACKAGE_PAIR,
    "with-edge-kind": 'identity   = ["src.package", "dst.package", "edge.kind"]',
}
RENDER = "posthog/temporal/stock_render/render.py"
RENDER_MOVED = "products/pantry/backend/temporal/stock_render/render.py"
RENDER_TEXT = (
    "from products.larder.backend.facade.stock import larder_count\n\n\n"
    "def render_stock(item_id: int) -> str:\n    return str(larder_count(item_id))\n"
)
PANTRY = {
    "products/pantry/__init__.py": "",
    "products/pantry/backend/__init__.py": "",
    "products/pantry/backend/facade/__init__.py": "",
    "products/pantry/backend/facade/api.py": "def pantry_size() -> int:\n    return 3\n",
}
LARDER_RESTOCK = "products/larder/backend/facade/api.py"


def larder_restock(render_module: str) -> str:
    return f"from {render_module} import render_stock\n\n\ndef restock_label(item_id: int) -> str:\n" + (
        "    return render_stock(item_id)\n"
    )


LARDER = {
    "products/larder/__init__.py": "",
    "products/larder/backend/__init__.py": "",
    "products/larder/backend/facade/__init__.py": "",
    "products/larder/backend/facade/stock.py": "def larder_count(item_id: int) -> int:\n    return item_id\n",
}


def attic(name: str) -> dict[str, str]:
    """A product that imports cellar's facade; cellar imports it back."""
    return {
        f"products/{name}/__init__.py": "",
        f"products/{name}/backend/__init__.py": "",
        f"products/{name}/backend/facade/__init__.py": "",
        f"products/{name}/backend/facade/api.py": (
            "from products.cellar.backend.facade.api import cellar_shelves\n\n\n"
            "def attic_boxes() -> int:\n    return cellar_shelves() + 1\n"
        ),
    }


def cellar(attic_name: str) -> dict[str, str]:
    return {
        "products/cellar/__init__.py": "",
        "products/cellar/backend/__init__.py": "",
        "products/cellar/backend/facade/__init__.py": "",
        "products/cellar/backend/facade/api.py": "def cellar_shelves() -> int:\n    return 2\n",
        "products/cellar/backend/facade/boxes.py": (
            f"from products.{attic_name}.backend.facade import api\n\n\n"
            "def box_count() -> int:\n    return api.attic_boxes()\n"
        ),
    }


def barn(shed_name: str) -> dict[str, str]:
    """A product that imports shed's facade; shed imports it back."""
    return {
        "products/barn/__init__.py": "",
        "products/barn/backend/__init__.py": "",
        "products/barn/backend/facade/__init__.py": "",
        "products/barn/backend/facade/api.py": (
            f"from products.{shed_name}.backend.facade.api import shed_tools\n\n\n"
            "def barn_stalls() -> int:\n    return 4\n\n\n"
            "def barn_tools() -> int:\n    return shed_tools() + 1\n"
        ),
    }


SHED_API = (
    "import importlib\n\n"
    "from products.barn.backend.facade.api import barn_stalls\n\n\n"
    "def shed_tools() -> int:\n    return barn_stalls() + 1\n"
)
# What the head adds to the renamed shed: a dotted-path edge to barn, beside the old import edge.
HUT_LOAD = (
    "\n\ndef hut_stalls() -> int:\n"
    '    return importlib.import_module("products.barn.backend.facade.api").barn_stalls()\n'
)


def shed(name: str, api: str) -> dict[str, str]:
    return {
        f"products/{name}/__init__.py": "",
        f"products/{name}/backend/__init__.py": "",
        f"products/{name}/backend/facade/__init__.py": "",
        f"products/{name}/backend/facade/api.py": api,
    }


def set_cycle_identity(repo: Path, identity: str) -> None:
    """Sets the identity line of the cycle rule in the laid preset."""
    preset = repo / PRESET
    head, rule, rest = preset.read_text().partition(f"[rules.{RULE}]")
    assert rule, "the preset has no cycle rule"
    assert PACKAGE_PAIR in rest, "the preset's cycle rule has another identity"
    preset.write_text(head + rule + rest.replace(PACKAGE_PAIR, identity, 1))


@pytest.fixture(scope="module", params=sorted(IDENTITIES))
def compared(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """What `compare` prints for the head against the base, each committed with its ledger written
    (the head's with `--record-growth`, so only growth can fail the comparison)."""
    native_module()
    root = tmp_path_factory.mktemp("cycle-moves")
    base = root / "base"
    with pytest.MonkeyPatch.context() as patch, stub_site():
        patch.setenv("XDG_CACHE_HOME", str(root / "cache"))
        copy_tree(base)
        set_cycle_identity(base, IDENTITIES[request.param])
        for product in FAILING_CLAIMS:
            (base / "products" / product / "turbo.json").unlink()
        write(base, "hoglint.exceptions.toml", "schema = 1\n")
        write(base, "posthog/temporal/stock_render/__init__.py", "")
        write(base, RENDER, RENDER_TEXT)
        laid = {**PANTRY, **LARDER, **attic("attic"), **cellar("attic"), **barn("shed"), **shed("shed", SHED_API)}
        for path, text in laid.items():
            write(base, path, text)
        write(base, LARDER_RESTOCK, larder_restock("posthog.temporal.stock_render.render"))
        written = run(base, root / "base-write", lambda c: c.check(False, True, False, True))
        assert written.startswith("exit 0"), written
        git(base, "add", "-A")
        git(base, "commit", "-qm", "base")
        git(base, "branch", "base")
        head = root / "head"
        shutil.copytree(base, head, symlinks=True)
        write(head, "products/pantry/backend/temporal/__init__.py", "")
        git(head, "mv", "posthog/temporal/stock_render", "products/pantry/backend/temporal/stock_render")
        write(head, LARDER_RESTOCK, larder_restock("products.pantry.backend.temporal.stock_render.render"))
        git(head, "mv", "products/attic", "products/loft")
        write(
            head, "products/cellar/backend/facade/boxes.py", cellar("loft")["products/cellar/backend/facade/boxes.py"]
        )
        git(head, "mv", "products/shed", "products/hut")
        write(head, "products/hut/backend/facade/api.py", SHED_API + HUT_LOAD)
        write(head, "products/barn/backend/facade/api.py", barn("hut")["products/barn/backend/facade/api.py"])
        rewritten = run(head, root / "head-write", lambda c: c.check(False, True, False, True))
        assert rewritten.startswith("exit 0"), rewritten
        git(head, "add", "-A")
        git(head, "commit", "-qm", "head")
        yield run(head, root / "compare", compare)


def section(out: str, title: str) -> list[str]:
    """The rows of one section of compare's output, empty when it is not printed."""
    lines = out.splitlines()
    for at, line in enumerate(lines):
        if line.startswith(f"{title} ("):
            rows = []
            for row in lines[at + 1 :]:
                if not row.startswith("  "):
                    break
                rows.append(row.strip())
            return rows
    return []


def cycle_rows(rows: list[str]) -> list[str]:
    return sorted(row for row in rows if row.startswith(f"{RULE} "))


def test_a_cycle_the_base_did_not_report_is_code_growth(compared: str) -> None:
    """`CY05`: the moved module's edges were core edges at the base, so the cycle is new debt. The
    same move stays admitted for a rule that is no cycle rule (D135)."""
    assert compared.startswith("exit 1"), compared
    grown = section(compared, "code growth (fails)")
    assert f"{RULE} larder pantry: 0 -> 1" in grown, compared
    assert f"{RULE} pantry larder: 0 -> 1" in grown, compared
    moved = "public-surface products.pantry.backend.temporal.stock_render.render.render_stock import larder: 0 -> 1"
    assert moved in section(compared, "admitted moves (review)"), compared


def test_a_renamed_product_keeps_its_reported_cycle_as_an_admitted_move(compared: str) -> None:
    """`CY06`: the cycle between cellar and attic was reported; renaming attic moves it."""
    admitted = cycle_rows(section(compared, "admitted moves (review)"))
    assert f"{RULE} cellar loft: 0 -> 1" in admitted, compared
    assert f"{RULE} loft cellar: 0 -> 1" in admitted, compared


def test_a_renamed_cycle_with_a_new_witness_of_another_kind_is_code_growth(compared: str) -> None:
    """`CY07`: the rename brings a new edge of another kind from hut to barn, a witness of the row
    after the old import. Each witness is judged under its own `edge.*` values, so the new edge is
    no coupling of the base, also when the row's identity holds the kind of its first edge."""
    assert section(compared, "code growth (fails)") == [
        f"{RULE} hut barn: 0 -> 1",
        f"{RULE} larder pantry: 0 -> 1",
        f"{RULE} pantry larder: 0 -> 1",
    ], compared
    assert cycle_rows(section(compared, "admitted moves (review)")) == [
        f"{RULE} barn hut: 0 -> 1",
        f"{RULE} cellar loft: 0 -> 1",
        f"{RULE} loft cellar: 0 -> 1",
    ], compared
