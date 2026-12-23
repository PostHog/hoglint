"""When a quick check needs the inputs of the pack symbol facts: a served rule that reads a fact, or
two kinds a fact may give one symbol (hoglint/focused/symbols.py `fact_keys_read`)."""

from __future__ import annotations

from pathlib import Path

import pytest

from hoglint.focused.symbols import fact_keys_read
from rules.support import config_from

GATE = """
schema = 1

[fields]
tier = {{ type = "enum", values = ["core", "product"] }}
app = {{ type = "id", on = "symbol" }}
silo = {{ type = "enum", values = ["cell", "control"], on = "symbol", required_on = "kind == 'held'" }}

[kinds]
{kinds}

[rules.core-reads]
primitive = "edge"
kinds = ["import"]
from = "src.tier == 'core'"
deny = "{deny}"
identity = {identity}
growth_key = ["src.module", "dst.module"]
"""
PAIR = '"module-pair"'
PRODUCT = "dst.tier == 'product'"
HELD = "dst.kind == 'held'"
MODEL = 'held = { decl = "model", abstract = false }'
SUBCLASS = 'held = { subclass_of = ["django.db.models.Model"] }'
CONCRETE = 'held = { subclass_of = ["django.db.models.Model"], abstract = false }'
DECORATED = 'held = { decorated_by = ["celery.shared_task"] }'
HELD_MODEL = '\nheld_model = { decl = "model" }'
OTHER = '\nother = { subclass_of = ["django.db.models.Manager"] }'


def pair_and(column: str) -> str:
    return f'["src.module", "dst.module", "{column}"]'


@pytest.mark.parametrize(
    ("kinds", "deny", "identity", "keys"),
    [
        (MODEL, PRODUCT, PAIR, set()),
        (MODEL, HELD, PAIR, {"kind", "decl", "abstract"}),
        # A kind reads the facts its own tests read.
        (SUBCLASS, HELD, PAIR, {"bases"}),
        (CONCRETE, HELD, PAIR, {"bases", "abstract"}),
        (DECORATED, HELD, PAIR, {"decorators"}),
        # A prefix reads every kind whose name starts with it.
        (SUBCLASS + HELD_MODEL, "dst.kind startswith 'held'", PAIR, {"bases", "kind", "decl"}),
        # A fact that puts a symbol into two kinds is a config error, whatever the rules read.
        (MODEL + OTHER, PRODUCT, PAIR, {"kind", "decl", "abstract", "bases"}),
        # A symbol field falls back to the symbol's fact of the same name.
        (MODEL, "dst.app == 'billing'", PAIR, {"app"}),
        # So does one whose domain compares a kind.
        (MODEL, "dst.silo == 'cell'", PAIR, {"silo"}),
        # `decl` reads the symbol's `decl` or `kind` fact.
        (MODEL, "dst.decl == 'model'", PAIR, {"kind", "decl"}),
        # An identity column moves the ledger key, as a selector moves a verdict, at every end.
        (MODEL, PRODUCT, pair_and("dst.app"), {"app"}),
        (MODEL, PRODUCT, pair_and("dst.kind"), {"kind", "decl", "abstract"}),
        (MODEL, PRODUCT, pair_and("surface.kind"), {"kind", "decl", "abstract"}),
        (MODEL, PRODUCT, pair_and("surface.app"), {"app"}),
        # An edge's own column is no entity's: `edge.kind` is the kind of the edge.
        (MODEL, PRODUCT, pair_and("edge.kind"), set()),
    ],
    ids=[
        "module-fields",
        "kind",
        "kind-by-base",
        "kind-by-base-not-abstract",
        "kind-by-decorator",
        "kind-by-prefix",
        "two-kinds",
        "symbol-field",
        "field-required-on-a-kind",
        "decl",
        "identity-symbol-field",
        "identity-kind",
        "identity-surface-kind",
        "identity-surface-field",
        "identity-edge-kind",
    ],
)
def test_the_pack_symbol_facts_a_check_reads(
    tmp_path: Path, kinds: str, deny: str, identity: str, keys: set[str]
) -> None:
    config = config_from(tmp_path, GATE.format(kinds=kinds, deny=deny, identity=identity))
    assert fact_keys_read(config, config.rules.values()) == keys
