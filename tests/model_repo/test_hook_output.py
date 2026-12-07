"""What the hook (`check --index`) and CI (`compare`) print on the model repository, held to stored
golden outputs: a clean commit, one new finding, 64 findings in six rules, a failed claim, a new
unknown, a stale ledger line, a lost level with `ledger shrink`, which keeps its line, an
exception without a reason, growth that a complete new exception carries to review, and a module with ledgered findings moved inside a product, moved with one new
use, and moved to another product, each with `check --write-ledger` and the hook after a write.
Two replay shapes hold their compare output: a product registering its own model into a core
registry, and a facade that hands a name out through a module `__getattr__`.
The 64-finding hook output stays under a harness's cap, and what a reader must see comes first.
Rewrite the golden files with `HOGLINT_REFRESH_GENERATED=1` and read the diff."""

from __future__ import annotations

import io
import os
import re
import ast
import shutil
import datetime
import contextlib
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from hoglint.cli import Commands
from hoglint.ledger.listing import WorktreeStatus
from hoglint.report import BLOCKING_CAUSES, BLOCKING_LABELS, CAP, CAUSE_WHY, View
from native.require import native_module

from model_repo.harness import TREE, copy_tree, stub_site

GOLDEN = Path(__file__).parent / "hook"
DAY = datetime.date(2026, 11, 17)
# The claims the model repository plants that fail Isolated: the base drops them, so its check is
# clean, and one scenario brings a claim back.
FAILING_CLAIMS = ("catalog", "gatekeeper", "inventory", "legacy", "reports")
SUMMARY_KEY = re.compile(r"hoglint-summary-p\d+-[0-9a-f]+")
# What the first 2,000 characters of a blocked hook output hold: a harness may show no more.
PREVIEW = 2000


def git(repo: Path, *args: str) -> None:
    command = ["git", "-C", str(repo), "-c", "commit.gpgsign=false", "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*command, *args], check=True, capture_output=True)


def run(repo: Path, work: Path, action: Callable[[Commands], int]) -> str:
    """One command in this process, as the CLI runs it: its exit code and what it printed."""
    WorktreeStatus.taken.pop(repo.resolve(), None)
    work.mkdir(parents=True, exist_ok=True)
    commands = Commands(repo, work, today=DAY)
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out), commands.stores.as_current():
            code = action(commands)
    finally:
        commands.snapshots.close()
    # A summary's key names the engine's sources, so it moves with any change to them.
    return SUMMARY_KEY.sub("hoglint-summary-<key>", f"exit {code}\n{out.getvalue()}")


def hook(commands: Commands) -> int:
    return commands.check(index=True, write_ledger=False, changed=False, view=View("hoglint check --index"))


def compare(commands: Commands) -> int:
    return commands.compare("base", View("hoglint compare"))


def write_ledger(commands: Commands) -> int:
    return commands.check(index=False, write_ledger=True, changed=False, view=View("hoglint check"))


def write(repo: Path, path: str, text: str) -> None:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text)


ONE_FINDING = (
    "posthog/api/price_badge.py",
    "from products.catalog.backend.logic.pricing import price_for\n\n\ndef badge(entry_id: int) -> str:\n"
    "    return f'{price_for(entry_id)} items'\n",
)
EXCEPTION = """schema = 1

[[exception]]
rule  = "core-internals"
match = {{ "dst.symbol" = "products.catalog.backend.logic.pricing.price_for", "src.module" = "posthog.api.price_badge" }}
{reason}owners = ["team-devex"]
scope = "prod"
review_by = 2027-03-01
"""
# The product logic modules whose public names the 64-finding change imports past their facades.
LOGIC = (
    "catalog/backend/logic/pricing.py",
    "catalog/backend/logic/limits.py",
    "catalog/backend/logic/exporters.py",
    "catalog/backend/logic/refs.py",
    "legacy/backend/logic/widgets.py",
    "inventory/backend/logic/stock.py",
    "shelf/backend/logic/labels.py",
)


def public_names(path: Path) -> list[str]:
    tree = ast.parse(path.read_text())
    return [
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and not node.name.startswith("_")
    ]


def sixty(repo: Path) -> None:
    """A change in several files: core and a product's presentation reach past facades, a facade
    hands out a model, production imports test code, a product queries another's model."""
    imports = []
    for relative in LOGIC:
        module = "products." + relative.removesuffix(".py").replace("/", ".")
        imports += [f"from {module} import {name}" for name in public_names(repo / "products" / relative)]
    imports = imports[:34]
    names = ", ".join(line.rsplit(" ", 1)[1] for line in imports)
    write(repo, "posthog/api/bulk_report.py", "\n".join(imports) + f"\n\n\nNAMES = [{names}]\n")
    presentation = [line for line in imports if "catalog" in line or "legacy" in line][:10]
    shown = ", ".join(line.rsplit(" ", 1)[1] for line in presentation)
    write(
        repo,
        "products/reports/backend/presentation/bulk.py",
        "\n".join(presentation)
        + "\nfrom products.reports.backend.logic.build import build\nfrom products.reports.backend.models import ReportRun\n\n\n"
        + f"def bulk_view(request):\n    return [build, ReportRun, {shown}]\n",
    )
    write(
        repo,
        "products/reports/backend/logic/bulk_models.py",
        "from products.catalog.backend.facade.models import CatalogEntry\n\n\n"
        "def stale(team_id: int):\n    return CatalogEntry.objects.filter(team_id=team_id)\n\n\n"
        "def first(team_id: int):\n    return CatalogEntry.objects.get(team_id=team_id)\n\n\n"
        "def bump(entry_id: int) -> None:\n    CatalogEntry.objects.filter(pk=entry_id).update(title='x')\n",
    )
    write(
        repo,
        "products/reports/backend/logic/fixtures_in_prod.py",
        "from products.catalog.backend.tests import factories\n"
        "from products.reports.backend.tests import test_widget_query\n\n\n"
        "FIXTURES = [factories, test_widget_query]\n",
    )
    api = repo / "products/inventory/backend/facade/api.py"
    api.write_text(
        api.read_text() + "\n\nfrom products.inventory.backend.models import StockItem\n\n\n"
        "def raw_item(team_id: int, item_id: int) -> StockItem:\n    return stock.get_item(team_id, item_id)\n\n\n"
        "def raw_items(team_id: int, items: list[StockItem]) -> list[StockItem]:\n    return items\n\n\n"
        "def loose(team_id: int, payload) -> dict:\n    return {}\n"
    )


def clean(repo: Path) -> None:
    write(
        repo,
        "products/inventory/backend/logic/totals.py",
        "def total(items: list[int]) -> int:\n    return sum(items)\n",
    )


def one_finding(repo: Path) -> None:
    write(repo, *ONE_FINDING)


def claim_fails(repo: Path) -> None:
    shutil.copy(TREE / "products/inventory/turbo.json", repo / "products/inventory/turbo.json")


LOADER = "import importlib\n\n\ndef load(product: str):\n    return importlib.import_module(f'products.{product}.backend.facade.api')\n"


def blocking_incomplete(repo: Path) -> None:
    write(repo, "posthog/api/plugin_loader.py", LOADER)


def many_problems(repo: Path) -> None:
    """Every planted claim fails and twelve new unknowns block, next to one new finding."""
    for product in FAILING_CLAIMS:
        shutil.copy(TREE / "products" / product / "turbo.json", repo / "products" / product / "turbo.json")
    for number in range(12):
        write(repo, f"posthog/api/plugin_loader_{number}.py", LOADER)
    write(repo, *ONE_FINDING)


def stale_ledger_line(repo: Path) -> None:
    write(repo, "posthog/api/widget_report.py", "from products.legacy.backend.facade.api import *  # noqa: F403\n")


def level_lost(repo: Path) -> None:
    """depot folds its contracts module into its api, so depot, which claims nothing, no longer
    passes Isolated (a facade needs a contracts module) and its level line goes stale: a person
    decides whether depot loses the level."""
    facade = repo / "products/depot/backend/facade"
    contracts = (facade / "contracts.py").read_text()
    (facade / "contracts.py").unlink()
    api = facade / "api.py"
    api.write_text(api.read_text().replace("from products.depot.backend.facade.contracts import BinCount\n", contracts))


def exception_no_reason(repo: Path) -> None:
    write(repo, *ONE_FINDING)
    write(repo, "hoglint.exceptions.toml", EXCEPTION.format(reason=""))


def exception_complete(repo: Path) -> None:
    write(repo, *ONE_FINDING)
    reason = 'reason = "the badge needs the price until the facade has it"\n'
    write(repo, "hoglint.exceptions.toml", EXCEPTION.format(reason=reason))


# A module with a ledgered public-surface finding that no other module imports.
SHELF_COUNTS = "products/reports/backend/logic/shelf_counts.py"


def move_in_product(repo: Path) -> None:
    (repo / SHELF_COUNTS).rename(repo / "products/reports/backend/logic/shelf_totals.py")


def move_with_new_use(repo: Path) -> None:
    moved = repo / "products/reports/backend/logic/shelf_totals.py"
    (repo / SHELF_COUNTS).rename(moved)
    moved.write_text(
        "from products.shelf.backend.logic.count import shelf_count\n"
        "from products.shelf.backend.logic.labels import label_for\n\n\n"
        "def shelves_in_report(team_id: int) -> int:\n    return shelf_count(team_id) + len(label_for(team_id))\n"
    )


def move_across_products(repo: Path) -> None:
    (repo / SHELF_COUNTS).rename(repo / "products/legacy/backend/logic/shelf_counts.py")


def registration(repo: Path) -> None:
    """The replay's registration shape (PostHog #128984): core stops importing a product's model,
    and the product's AppConfig hands the model to core's registry instead."""
    write(
        repo,
        "posthog/models/resource_transfer/visitors.py",
        "from products.catalog.backend.models import CatalogEntry\n"
        "from products.legacy.backend.models import Widget\n\n"
        'VISITED = {"entry": CatalogEntry, "widget": Widget}\n',
    )
    apps = repo / "products/inventory/backend/apps.py"
    text = apps.read_text()
    text = text.replace(
        "from products.inventory.backend.facade.hooks import register_restock_hook\n",
        "from posthog.models.resource_transfer.registered_models import register_model\n"
        "from products.inventory.backend.facade.hooks import register_restock_hook\n",
    )
    text = text.replace(
        "        from products.inventory.backend.logic.stock import log_restock\n",
        "        from products.inventory.backend.logic.stock import log_restock\n"
        "        from products.inventory.backend.models import StockItem\n\n"
        '        register_model("stock", StockItem)\n',
    )
    apps.write_text(text)


REORDER_IMPORT = "from products.inventory.backend.logic.reorder_points import reorder_point as reorder_point\n"
LAZY_REORDER_POINT = """

def __getattr__(name: str):
    if name != "reorder_point":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    from products.inventory.backend.logic.reorder_points import reorder_point

    globals()[name] = reorder_point
    return reorder_point
"""


def lazy_export(repo: Path) -> None:
    """The replay's lazy export shape (PostHog #129511). The base: a core test imports a function
    past the facade that re-exports it, a bypass the ledger holds. The change: the facade hands the
    function out through a module `__getattr__` (PEP 562) instead of an import; the test is
    unchanged."""
    write(
        repo,
        "posthog/test/test_reorder_points.py",
        "from products.inventory.backend.logic.reorder_points import reorder_point\n\n\n"
        "def test_reorder_point():\n    assert reorder_point is not None\n",
    )
    recorded = run(repo, repo.parent / "work-lazy-export-base", lambda c: c.check(False, True, False, True))
    # facade-bypass blocks the bypass itself; the base holds it in the ledger, as old debt.
    assert "added  facade-bypass\tproducts.inventory.backend.logic.reorder_points.reorder_point" in recorded, recorded
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "a core test past the facade")
    git(repo, "branch", "-f", "base")
    api = repo / "products/inventory/backend/facade/api.py"
    text = api.read_text()
    assert REORDER_IMPORT in text
    typed = "from typing import TYPE_CHECKING\n\n"
    typed += "if TYPE_CHECKING:\n    from products.inventory.backend.logic.reorder_points import reorder_point\n"
    api.write_text(typed + text.replace(REORDER_IMPORT, "") + LAZY_REORDER_POINT)


SCENARIOS: dict[str, Callable[[Path], None]] = {
    "clean": clean,
    "one-finding": one_finding,
    "sixty-findings": sixty,
    "claim-fails": claim_fails,
    "blocking-incomplete": blocking_incomplete,
    "many-problems": many_problems,
    "stale-ledger-line": stale_ledger_line,
    "level-lost": level_lost,
    "exception-no-reason": exception_no_reason,
    "exception-complete": exception_complete,
    "move-in-product": move_in_product,
    "move-with-new-use": move_with_new_use,
    "move-across-products": move_across_products,
    "registration": registration,
    "lazy-export": lazy_export,
}
# The scenarios whose compare output is held too.
COMPARED = ("sixty-findings", "exception-complete", "registration", "lazy-export")
# The scenarios that move a module: `check --write-ledger` without a person's switch, then the
# hook again with the ledger it wrote staged.
MOVES = ("move-in-product", "move-with-new-use", "move-across-products")


@pytest.fixture(scope="module")
def base(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    native_module()
    root = tmp_path_factory.mktemp("hook-output")
    repo = root / "base"
    with pytest.MonkeyPatch.context() as patch, stub_site():
        patch.setenv("XDG_CACHE_HOME", str(root / "cache"))
        copy_tree(repo)
        for product in FAILING_CLAIMS:
            (repo / "products" / product / "turbo.json").unlink()
        write(repo, "hoglint.exceptions.toml", "schema = 1\n")
        assert run(repo, root / "work", lambda c: c.check(False, True, False, True)).startswith("exit 0")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "base")
        git(repo, "branch", "base")
        yield repo


@pytest.fixture(scope="module")
def outputs(base: Path) -> dict[str, str]:
    """Each scenario's hook output, and the compare output of the compared ones."""
    found: dict[str, str] = {}
    with pytest.MonkeyPatch.context() as patch, stub_site():
        patch.setenv("XDG_CACHE_HOME", str(base.parent / "cache"))
        for name, change in SCENARIOS.items():
            repo = base.parent / name
            shutil.copytree(base, repo, symlinks=True)
            change(repo)
            git(repo, "add", "-A")
            found[f"{name}.hook"] = run(repo, base.parent / f"work-{name}", hook)
            if name in MOVES:
                written = run(repo, base.parent / f"work-{name}-write", write_ledger)
                found[f"{name}.write-ledger"] = written
                if written.startswith("exit 0"):
                    git(repo, "add", "--", "hoglint.ledger")
                    found[f"{name}.rehook"] = run(repo, base.parent / f"work-{name}-rehook", hook)
            if name == "level-lost":
                found[f"{name}.shrink"] = run(repo, base.parent / f"work-{name}-shrink", lambda c: c.shrink_ledger())
            if name in COMPARED:
                git(repo, "commit", "-qm", name)
                found[f"{name}.compare"] = run(repo, base.parent / f"work-{name}-ci", compare)
    return found


def test_the_hook_and_compare_print_their_golden_outputs(outputs: dict[str, str]) -> None:
    if os.environ.get("HOGLINT_REFRESH_GENERATED"):
        GOLDEN.mkdir(exist_ok=True)
        for name, text in outputs.items():
            (GOLDEN / f"{name}.txt").write_text(text)
    moved = [name for name, text in outputs.items() if (GOLDEN / f"{name}.txt").read_text() != text]
    assert moved == []


def test_a_large_change_leads_with_what_a_reader_must_see_and_stays_under_the_cap(outputs: dict[str, str]) -> None:
    printed = outputs["sixty-findings.hook"].split("\n", 1)[1]
    assert len(printed) <= CAP, len(printed)
    preview = printed[:PREVIEW]
    assert preview.startswith("hoglint: this commit is blocked: 64 new findings.")
    assert "New findings by rule:\n    27  core-internals\n" in preview
    assert "Do not hand-edit hoglint.ledger, hoglint.exceptions.toml, hoglint.toml or a preset" in preview
    assert "  see: hoglint explain public-surface\n" in preview
    assert "hoglint check --index --all" in printed
    assert "hoglint help hook" in printed


def test_a_product_registering_its_own_model_takes_core_nothing(outputs: dict[str, str]) -> None:
    # The product hands the model over and core does not reach in, so core-internals has no row
    # (D130). The registration stays visible as a public-surface crossing of the registry's module.
    compared = outputs["registration.compare"]
    growth = compared.split("code growth (fails)")[1].split("\n\n")[0]
    assert "core-internals" not in growth, compared
    assert "public-surface products.inventory.backend.models.StockItem reference core: 0 -> 1" in compared, compared


def test_a_lazy_export_keeps_an_unchanged_core_import_of_the_name_passing(outputs: dict[str, str]) -> None:
    compared = outputs["lazy-export.compare"]
    assert compared.startswith("exit 0\n"), compared
    assert "facade-bypass" not in compared.split("Needs a person's review")[0], compared


def test_every_cause_that_blocks_has_its_own_why() -> None:
    assert set(CAUSE_WHY) == BLOCKING_LABELS | {cause.value for cause in BLOCKING_CAUSES}


def test_many_problems_stay_under_the_cap_and_leave_the_first_finding_in_the_preview(outputs: dict[str, str]) -> None:
    printed = outputs["many-problems.hook"].split("\n", 1)[1]
    assert len(printed) <= CAP, len(printed)
    assert "core-internals: posthog.api.price_badge names" in printed[:PREVIEW]
    assert "\nMore problems:\n5 groups claim a level and fail it.\n" in printed
