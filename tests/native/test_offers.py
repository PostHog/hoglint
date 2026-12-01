"""The exact offer of a row (src/link/rules/offers.rs): the export name that hands the row's origin
to its source, for the rules `[locks] bypass` names."""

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

[[assign]]
match = "products/{product}/**"
set = { package = "{product}", tier = "product" }

[[assign]]
match = "core/**"
set = { package = "core", tier = "core" }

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

[rules.public-surface]
primitive = "entrypoint"
kinds = ["import", "reference"]
select = "src.package != dst.package and dst.tier == 'product'"
endpoint = "surface"
uses_at_import = true
identity = ["dst.symbol", "src.module", "edge.kind"]
growth_key = ["dst.symbol", "edge.kind", "src.package"]
report = "advisory"
ledger = false

[rules.core-internals]
primitive = "entrypoint"
kinds = ["import", "reference"]
select = "src.tier == 'core' and src.package != dst.package and dst.tier == 'product'"
endpoint = "origin"
uses_at_import = true
allow = "surface.exported"
identity = ["dst.symbol", "src.module", "edge.kind"]
growth_key = ["dst.symbol", "edge.kind", "src.package"]
report = "advisory"
ledger = false

[locks]
crossings = ["public-surface", "core-internals"]
bypass = ["public-surface"]
core = { tier = "core" }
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


def offers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str]) -> dict[str, str]:
    """Source module -> the offer of its public-surface row."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    repo = tmp_path / "repo"
    write_files(repo, files)
    git_in(repo, "init", "-q")
    git_in(repo, "add", "-A")
    work = tmp_path / "work"
    work.mkdir()
    run = Commands(repo, work).runner.run(repo)
    table = run.result.runs["public-surface"].findings
    return {table.identity(row)[1]: offer for row, offer in enumerate(table.offers())}


@needs_extractor
def test_a_row_names_the_export_that_hands_its_origin_to_its_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert offers(tmp_path, monkeypatch, FILES) == {
        "products.alerts.use": "products.billing.facade.charge",
        # No export hands out `secret`.
        "products.alerts.other": "",
        # The door hands out `refund` to crm only.
        "products.alerts.door_use": "",
        "products.crm.door_use": "products.billing.door.refund",
        # Codex hole 1: an import of a whole module is offered what an export offers of that
        # module's names. Core makes no reference edge for `logic.charge()`, so the import is the
        # only row there is, whatever the code reads through the module.
        "products.alerts.module_use": "products.billing.facade.charge",
        "products.alerts.plain_module": "products.billing.facade.charge",
        # No export offers a name of `tools`.
        "products.alerts.tools_use": "",
    }


@needs_extractor
def test_a_rule_that_no_lock_names_gets_no_offers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    without = CONFIG.replace('crossings = ["public-surface", "core-internals"]', 'crossings = ["core-internals"]')
    files = {**FILES, "hoglint.toml": without.replace('bypass = ["public-surface"]', "bypass = []")}
    assert set(offers(tmp_path, monkeypatch, files).values()) == {""}
