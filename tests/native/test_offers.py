"""The exact offer of a row (src/link/rules/offers.rs): the export name that hands the row's origin
to its source, for a rule with `offered`, which keeps its rows by it."""

from __future__ import annotations

from pathlib import Path

import pytest

from hoglint.cli import Commands
from rules.test_compare import git_in, needs_extractor, write_files

CONFIG = """
schema = 1

[discovery]
first_party = ["products", "core"]

[fields]
package = { type = "id", required_on = ["products/**", "core/**"] }
tier = { type = "enum", values = ["core", "product"], required_on = ["products/**", "core/**"] }
testcode = { type = "bool" }

[[assign]]
match = "products/{product}/**"
set = { package = "{product}", tier = "product" }

[[assign]]
match = "core/**"
set = { package = "core", tier = "core" }

[[assign]]
match = "**/test_*.py"
set = { testcode = true }

[roles]
group = "package"

[shapes.contract]
data = ["frozen-dataclass"]

[exports.facade]
within = "products/{product}"
paths = ["facade.py"]
audience = "*"
shape = "contract"

[exports.door]
within = "products/{product}"
paths = ["door.py"]
audience = "src.package == 'crm'"
shape = "contract"

# PostHog's shape: crossings past an export are listed, never debt, and the ledger keeps what
# was won (removal records, clean packages). An object an export offers is facade-bypass's.
[rules.public-surface]
primitive = "entrypoint"
kinds = ["import", "reference", "dotted-path"]
select = "src.package != dst.package and dst.tier == 'product'"
endpoint = "surface"
uses_at_import = true
offered = false
identity = ["dst.symbol", "src.module", "edge.kind"]
report = "advisory"
ledger = false
removals = true

[rules.facade-bypass]
primitive = "entrypoint"
kinds = ["import", "reference", "dotted-path"]
select = "src.package != dst.package and dst.tier == 'product'"
endpoint = "origin"
uses_at_import = true
offered = true
allow = "surface.exported and surface.package == dst.package"
identity = ["dst.symbol", "src.module", "edge.kind"]
growth_key = ["dst.symbol", "src.module", "edge.kind"]

[rules.core-internals]
primitive = "entrypoint"
kinds = ["import", "reference", "dotted-path"]
select = "src.tier == 'core' and src.package != dst.package and dst.tier == 'product'"
endpoint = "origin"
uses_at_import = true
offered = false
allow = "surface.exported and surface.package == dst.package"
identity = ["dst.symbol", "src.module", "edge.kind"]
growth_key = ["dst.symbol", "edge.kind", "src.package", "src.testcode"]
"""

LOGIC = "products.billing.logic"
FILES = {
    "hoglint.toml": CONFIG,
    "products/__init__.py": "",
    "products/billing/__init__.py": "",
    "products/billing/logic.py": "def charge():\n    return 1\n\n\ndef refund():\n    return 2\n\n\ndef secret():\n    return 3\n",
    "products/billing/facade.py": f"from {LOGIC} import charge as charge\n",
    "products/billing/door.py": f"from {LOGIC} import refund as refund\n",
    "products/alerts/__init__.py": "",
    "products/alerts/use.py": f"from {LOGIC} import charge\n",
    "products/alerts/other.py": f"from {LOGIC} import secret\n",
    "products/alerts/door_use.py": f"from {LOGIC} import refund\n",
    "products/alerts/module_use.py": "from products.billing import logic\n\n\ndef run():\n    return logic.charge()\n",
    "products/alerts/plain_module.py": "from products.billing import logic\n\n\ndef run():\n    return logic.secret()\n",
    "products/billing/tools.py": "def helper():\n    return 4\n",
    "products/alerts/tools_use.py": "from products.billing import tools\n\n\ndef run():\n    return tools.helper()\n",
    "products/crm/__init__.py": "",
    "products/crm/door_use.py": f"from {LOGIC} import refund\n",
}


def rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str], rule: str) -> dict[str, str]:
    """Source module -> the offer of its row of `rule`."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    repo = tmp_path / "repo"
    write_files(repo, files)
    git_in(repo, "init", "-q")
    git_in(repo, "add", "-A")
    work = tmp_path / "work"
    work.mkdir()
    run = Commands(repo, work).runner.run(repo)
    table = run.result.runs[rule].findings
    return {table.identity(row)[1]: offer for row, offer in enumerate(table.offers())}


@needs_extractor
def test_facade_bypass_keeps_the_rows_an_export_offers_and_names_the_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert rows(tmp_path, monkeypatch, FILES, "facade-bypass") == {
        "products.alerts.use": "products.billing.facade.charge",
        # The door hands out `refund` to crm only.
        "products.crm.door_use": "products.billing.door.refund",
        # Codex hole 1: an import of a whole module is offered what an export offers of that
        # module's names. Core makes no reference edge for `logic.charge()`, so the import is the
        # only row there is, whatever the code reads through the module.
        "products.alerts.module_use": "products.billing.facade.charge",
        "products.alerts.plain_module": "products.billing.facade.charge",
    }


@needs_extractor
def test_public_surface_keeps_the_rows_no_export_offers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # One rule owns each coupling: what an export offers is facade-bypass's.
    assert rows(tmp_path, monkeypatch, FILES, "public-surface") == {
        "products.alerts.other": "",
        "products.alerts.door_use": "",
        "products.alerts.tools_use": "",
    }


@needs_extractor
def test_an_export_offers_an_object_its_package_owns_outside_its_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Attacker A5 (Dec 1): an assignment gives billing a module outside `products/billing`, and
    # billing's facade exports a function of it. The offer follows the package, not the path.
    config = CONFIG.replace(
        '[[assign]]\nmatch = "core/**"',
        '[[assign]]\nmatch = "core/billing_extra/**"\nset = { package = "billing", tier = "product" }\n'
        'override = true\n\n[[assign]]\nmatch = "core/**"',
    )
    files = {
        **FILES,
        "hoglint.toml": config,
        "core/__init__.py": "",
        "core/billing_extra/__init__.py": "",
        "core/billing_extra/calc.py": "def calc():\n    return 5\n",
        "products/billing/facade.py": FILES["products/billing/facade.py"]
        + "from core.billing_extra.calc import calc as calc\n",
        "products/alerts/calc_use.py": "from core.billing_extra.calc import calc\n",
    }
    found = rows(tmp_path, monkeypatch, files, "facade-bypass")
    assert found["products.alerts.calc_use"] == "products.billing.facade.calc"


@needs_extractor
@pytest.mark.parametrize("rule", ["facade-bypass", "public-surface"])
def test_a_row_whose_edge_resolves_to_nothing_is_kept_whatever_the_rule_keeps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rule: str
) -> None:
    # Codex, PR #2: whether an export offers an unresolved name is unknown, not no. Each rule keeps
    # the row, so its `on_unresolved` judges it.
    files = {**FILES, "products/alerts/lost.py": "from products.billing.missing import thing\n"}
    assert rows(tmp_path, monkeypatch, files, rule)["products.alerts.lost"] == ""
