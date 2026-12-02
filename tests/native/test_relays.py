"""What a rule reads of a module whose own imports no rule judges (D140, D141): `excluded` says that
discovery excludes the module's file, `module_context` where the module's own code runs. A rule that
denies them catches a helper that relays a coupling past every rule: code a rule judges imports a
name from a migration, a history module or an excluded file, and that module imports what the rule
would deny. Migrations and history importing each other stay clean, and so does an excluded file,
which no edge starts from.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hoglint.native.parity import read_lines

from native.test_contract_slots import clean_dump

CONFIG = """
schema = 1

[discovery]
source_roots = ["."]
first_party = ["core", "products"]
exclude = ["products/*/evals/**"]
migrations = ["core/migrations/**"]

[fields]
history = { type = "bool" }

[[assign]]
match = "core/history/**"
set = { history = true }

[rules.unjudged-imports]
primitive = "edge"
kinds = ["import", "reference", "dotted-path"]
contexts = { exclude = ["migration"] }
from = "src.history != true"
endpoint = "surface"
deny = "'migration' in dst.module_context or dst.history == true or dst.excluded == true"
identity = "module-pair"
ledger = false
"""
INTERNAL = "from products.shop.backend.logic import charge\n\n\ndef wrapped():\n    return charge()\n"
TREE = {
    "hoglint.toml": CONFIG,
    "core/__init__.py": "",
    "core/plain.py": "def own():\n    pass\n",
    "core/migrations/__init__.py": "",
    "core/migrations/helpers.py": INTERNAL,
    "core/history/__init__.py": "",
    "core/history/helpers.py": INTERNAL,
    "products/__init__.py": "",
    "products/shop/__init__.py": "",
    "products/shop/backend/__init__.py": "",
    "products/shop/backend/logic.py": "def charge():\n    pass\n",
    "products/shop/evals/__init__.py": "",
    "products/shop/evals/bridge.py": "from products.shop.backend.logic import charge as charge\n",
    "products/shop/evals/runner.py": INTERNAL,
}
# (the file, its text, the findings as module pairs)
CASES = {
    "a name an excluded file re-exports": (
        "products/shop/backend/use.py",
        "from products.shop.evals.bridge import charge\n",
        [["products.shop.backend.use", "products.shop.evals.bridge"]],
    ),
    "a function an excluded file defines": (
        "products/shop/backend/use.py",
        "from products.shop.evals.runner import wrapped\n",
        [["products.shop.backend.use", "products.shop.evals.runner"]],
    ),
    "an excluded module read through its parent package": (
        "products/shop/backend/use.py",
        "import products.shop\n\n\ndef f():\n    return products.shop.evals.runner.wrapped()\n",
        [["products.shop.backend.use", "products.shop.evals.runner"]],
    ),
    "a helper in a migrations package": (
        "core/use.py",
        "from core.migrations.helpers import wrapped\n",
        [["core.use", "core.migrations.helpers"]],
    ),
    "a migration helper loaded by its dotted path": (
        "core/use.py",
        'import importlib\n\nhelpers = importlib.import_module("core.migrations.helpers")\n',
        [["core.use", "core.migrations.helpers"]],
    ),
    "a helper labelled history": (
        "core/use.py",
        "from core.history.helpers import wrapped\n",
        [["core.use", "core.history.helpers"]],
    ),
    # Clean neighbours.
    "a migration imports a migration helper": (
        "core/migrations/0002_use.py",
        "from core.migrations.helpers import wrapped\n",
        [],
    ),
    "a history module imports a history helper": (
        "core/history/use.py",
        "from core.history.helpers import wrapped\n",
        [],
    ),
    "a history module imports a migration helper": (
        "core/history/use.py",
        "from core.migrations.helpers import wrapped\n",
        [],
    ),
    "an excluded file imports another excluded file": (
        "products/shop/evals/more.py",
        "from products.shop.evals.runner import wrapped\n",
        [],
    ),
    "a module the rules judge": (
        "core/use.py",
        "import os\n\nfrom core.plain import own\nfrom products.shop.backend.logic import charge\n",
        [],
    ),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_an_import_of_a_module_no_rule_judges_is_read_as_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    path, text, findings = CASES[case]
    out = clean_dump(tmp_path, TREE, {path: text}, monkeypatch)
    rows = read_lines(out / "findings.jsonl")
    assert sorted(row[1] for row in rows if row[0] == "unjudged-imports") == findings
