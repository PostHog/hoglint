from __future__ import annotations

import gc
import weakref
from pathlib import Path

import pytest

from hoglint.adapters.codeowners import CodeownersFile
from hoglint.config import ConfigError
from hoglint.config.model import Config
from hoglint.labels import ProviderRunner, render
from hoglint.model import Graph, Resolution
from hoglint.native.labels import ModuleOwners, NativeLabeler
from hoglint.plugins import DirectoryFiles

from rules.engines import engine_of
from rules.support import GraphBuilder, config_from, native_graph, shape_config

CONFIG = """
schema = 1

[fields]
package = { type = "id", required_on = ["products/**", "posthog/**"] }
tier = { type = "enum", values = ["core", "product"] }
zone = { type = "zone" }
stage = { type = "enum", values = ["proto-product"] }
silo = { type = "enum", values = ["cell", "control"], on = "symbol", required_on = "kind == 'model'" }
owners = { type = "set" }
legacy = { type = "bool", required_on = "name == 'team'" }

[providers.codeowners]
use = "codeowners"
file = "CODEOWNERS"
sets = ["owners"]

[[assign]]
match = "products/{product}/**"
except = { product = ["legacy"] }
set = { package = "{product}", tier = "product" }

[[assign]]
match = "posthog/**"
set = { package = "core", tier = "core" }

[[assign]]
match = "posthog/egress/**"
set = { package = "egress", zone = "infrastructure" }
override = true

[[assign]]
symbols = { decorated_by = "lib.cell_silo_model" }
set = { silo = "cell" }

[kinds]
model = { subclass_of = "django.db.models.Model", abstract = false }

[registries.apps]
loader = "posthog.products.load_product_modules"
module = "products/{product}/backend/apps.py"
attribute = "APP"
lifecycle = "setup"

[zones]
within = "products/{product}"
infrastructure = {}
backend = { paths = ["backend/**"] }
facade = { parent = "backend", paths = ["backend/facade/**"] }
contracts = { parent = "facade", paths = ["backend/facade/contracts.py"] }
tests = { paths = ["**/tests/**"], override = true }
"""

CODEOWNERS = """
/posthog/egress/ @team-infra
*.py @team-fallback
/products/billing/ @team-billing
"""


def labels_of(config: Config, graph: Graph, root: Path) -> NativeLabeler:
    """The labels of a hand-built graph, read from the native evaluator once it has labelled
    every module."""
    engine = engine_of(config, native_graph(graph), root)
    engine.rule_context().find_conflicts()
    return engine.labeler


@pytest.fixture
def labeler(tmp_path: Path) -> NativeLabeler:
    config = config_from(tmp_path, CONFIG, {"CODEOWNERS": CODEOWNERS})
    graph = (
        GraphBuilder()
        .module(
            "products.billing.backend.facade.contracts",
            "products.billing.backend.apps",
            "products.billing.scripts.seed",
            "products.billing.backend.tests.test_api",
            "products.legacy.thing",
            "posthog.egress.client",
            "posthog.models.team",
            "tools.script",
        )
        .symbol("posthog.models.team.Team")
        .symbol("posthog.models.team.Mystery")
        .edge(
            "inherit",
            "posthog.models.team",
            "django.db.models.Model",
            resolution=Resolution.EXTERNAL,
            attrs=(("class", "Team"),),
        )
        .edge("decorate", "posthog.models.team", "lib.cell_silo_model", attrs=(("decorated", "Team"),))
        .edge(
            "inherit",
            "posthog.models.team",
            None,
            "something.Unknown",
            resolution=Resolution.UNRESOLVED,
            attrs=(("class", "Mystery"),),
        )
        .graph
    )
    return labels_of(config, graph, tmp_path)


@pytest.mark.parametrize(
    ("module", "field", "expected"),
    [
        ("products.billing.backend.facade.contracts", "zone", "contracts  (inside facade, backend)"),
        ("products.billing.backend.apps", "zone", "backend"),
        # product files outside the zone table get the default private zone, never unknown
        ("products.billing.scripts.seed", "zone", "internal"),
        ("products.billing.backend.tests.test_api", "zone", "tests"),
        ("products.billing.backend.apps", "package", "billing"),
        ("products.legacy.thing", "package", "unknown"),
        ("posthog.egress.client", "package", "egress"),
        ("posthog.egress.client", "zone", "infrastructure"),
        ("posthog.models.team", "zone", "none"),
        # outside the field's domain a missing value is a known none
        ("tools.script", "package", "none"),
        ("posthog.models.team", "stage", "none"),
    ],
)
def test_module_labels(labeler: NativeLabeler, module: str, field: str, expected: str) -> None:
    assert render(labeler.field_value(module, field)) == expected


@pytest.mark.parametrize(
    ("module", "owners"),
    [
        ("products.billing.backend.apps", ("@team-billing",)),
        ("posthog.egress.client", ("@team-fallback",)),  # the last matching CODEOWNERS line wins
        ("tools.script", ("@team-fallback",)),
        # a directory without `__init__.py`: a provider sets nothing on it
        ("products.billing", ()),
        ("nowhere.at.all", ()),
        (None, ()),
    ],
)
def test_owners_are_read_on_the_modules_path_with_no_link(
    tmp_path: Path, module: str | None, owners: tuple[str, ...]
) -> None:
    config = config_from(tmp_path, CONFIG + '\n[roles]\nowner = "owners"\n', {"CODEOWNERS": CODEOWNERS})
    modules = {
        "products.billing.backend.apps": "products/billing/backend/apps.py",
        "posthog.egress.client": "posthog/egress/client.py",
        "tools.script": "tools/script.py",
    }
    found = ModuleOwners(config, modules, ProviderRunner(config.providers.values(), DirectoryFiles(tmp_path)))
    assert found.of_module(module) == owners


def test_a_labeler_frees_its_graph_with_the_collector_off(tmp_path: Path) -> None:
    # A native run turns the cyclic collector off (`batch_mode`), so only reference counting frees
    # what a run drops.
    config = config_from(tmp_path, CONFIG + '\n[roles]\nowner = "owners"\n', {"CODEOWNERS": CODEOWNERS})
    team = "posthog.models.team.Team"
    graph = native_graph(GraphBuilder().module("posthog.models.team").symbol(team).graph)
    labeler = NativeLabeler(config, graph, ProviderRunner(config.providers.values(), DirectoryFiles(tmp_path)))
    assert labeler.module_of_symbol(team) == "posthog.models.team"
    assert labeler.facts.ancestors(team) == (frozenset(), True)
    assert labeler.owners.of_module("posthog.models.team") == ("@team-fallback",)
    kept = [weakref.ref(found) for found in (graph, labeler.index, labeler.facts, labeler.owners)]
    enabled = gc.isenabled()
    gc.disable()
    try:
        del graph, labeler
        assert [type(found()).__name__ for found in kept if found() is not None] == []
    finally:
        if enabled:
            gc.enable()


def test_symbol_labels_kinds_and_domains(labeler: NativeLabeler) -> None:
    team, mystery, ghost = "posthog.models.team.Team", "posthog.models.team.Mystery", "posthog.models.team.Ghost"
    entities = [
        ("posthog.models.team", team, None),
        # a base that did not resolve leaves the kind unknown; no assignment sets its silo
        ("posthog.models.team", mystery, None),
        # without facts an entity's symbol has an unknown kind: an entity is first-party
        ("posthog.models.team", ghost, None),
        (None, "elsewhere.Ghost", None),
    ]
    assert labeler.entity_identities(("kind", "silo"), entities) == [
        ("model", "cell"),
        ("?", "-"),
        ("?", "-"),
        ("?", "-"),
    ]


def test_a_module_field_domain_is_the_modules_whichever_symbol_asks_first(labeler: NativeLabeler) -> None:
    entities = [("posthog.models.team", "posthog.models.team.Team", None), ("posthog.models.team", None, None)]
    assert labeler.entity_identities(("legacy",), entities) == [("?",), ("?",)]


@pytest.mark.parametrize(
    ("pattern", "path", "owned"),
    [
        ("/docs/*", "docs/a.md", True),
        ("/docs/*", "docs/sub/b.md", False),
        ("/docs/", "docs/sub/b.md", True),
        ("docs/", "x/docs/a.md", True),
        ("/apps/github", "apps/github/x/y.py", True),
        ("apps/github", "lib/apps/github/x.py", False),
        ("*.js", "a/b/c.js", True),
        ("**/logs", "a/logs/x.txt", True),
        ("docs/**", "docs/a/b.md", True),
        ("/scripts/*.sh", "scripts/x/a.sh", False),
        ("/src/{x}/", "src/y/a.py", False),
    ],
)
def test_codeowners_patterns_follow_github(pattern: str, path: str, owned: bool) -> None:
    assert (CodeownersFile(f"{pattern} @team").owners(path) is not None) is owned


def test_conflicting_assignments_are_a_config_error(tmp_path: Path) -> None:
    text = CONFIG.replace(
        'set = { package = "egress", zone = "infrastructure" }\noverride = true', 'set = { package = "egress" }'
    )
    config = config_from(tmp_path, text, {"CODEOWNERS": CODEOWNERS})
    graph = GraphBuilder().module("posthog.egress.client").graph
    with pytest.raises(ConfigError, match="field 'package' set differently"):
        engine_of(config, native_graph(graph), tmp_path).evaluate()


UNREAD_CONFLICTS = """
schema = 1

[fields]
silo = { type = "enum", values = ["cell", "control"], on = "symbol" }

[kinds]
model = { subclass_of = "django.db.models.Model" }
"""


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ('[kinds.cell]\ndecorated_by = "lib.cell_silo_model"\n', "posthog.models.team.Team: matches kinds"),
        ('[kinds.base]\nsubclass_of = "django.db.models.Model"\n', "django.db.models.Model: matches kinds"),
        (
            '[[assign]]\nsymbols = { decorated_by = "lib.cell_silo_model" }\nset = { silo = "cell" }\n\n'
            '[[assign]]\nmatch = "posthog/**"\nsymbols = { subclass_of = "django.db.models.Model" }\n'
            'set = { silo = "control" }\n',
            "posthog.models.team.Team: field 'silo' set differently",
        ),
    ],
)
def test_symbol_conflicts_are_a_config_error_when_no_rule_reads_the_symbol(
    tmp_path: Path, extra: str, message: str
) -> None:
    config = config_from(tmp_path, UNREAD_CONFLICTS + extra)
    graph = (
        GraphBuilder()
        .module("posthog.models.team")
        .symbol("posthog.models.team.Team")
        .edge(
            "inherit",
            "posthog.models.team",
            "django.db.models.Model",
            resolution=Resolution.EXTERNAL,
            attrs=(("class", "Team"),),
        )
        .edge("decorate", "posthog.models.team", "lib.cell_silo_model", attrs=(("decorated", "Team"),))
        .graph
    )
    with pytest.raises(ConfigError, match=message):
        engine_of(config, native_graph(graph), tmp_path).evaluate()


def test_explain_names_each_source(labeler: NativeLabeler) -> None:
    rows = {name: (value, source) for name, value, source in labeler.explain("posthog.egress.client")}
    assert rows["package"] == ("egress", "[[assign]] posthog/egress/**  (hoglint.toml)")
    assert rows["zone"] == ("infrastructure", "[[assign]] posthog/egress/**  (hoglint.toml)")
    assert rows["owners"] == ("@team-fallback", "provider codeowners (codeowners)")
    assert rows["stage"] == ("none", "outside the field's domain")
    billing = {name: (value, source) for name, value, source in labeler.explain("products.billing.backend.apps")}
    assert billing["zone"] == ("backend", "zones.backend (hoglint.toml)")
    assert billing["registry"] == ("apps", "registries")
    assert billing["lifecycle"] == ("setup", "registries.apps.lifecycle")
    seed = {name: (value, source) for name, value, source in labeler.explain("products.billing.scripts.seed")}
    assert seed["zone"] == ("internal", "default private zone under products/{product}")


PACKAGE_ASSIGN = """
schema = 1

[fields]
package = { type = "id" }

[[assign]]
match = "products/{product}/**"
set = { package = "{product}" }
"""


def test_runs_with_the_same_policy_keep_the_sources_of_their_own_config(tmp_path: Path) -> None:
    inline = config_from(tmp_path / "inline", PACKAGE_ASSIGN)
    split = config_from(tmp_path / "split", 'schema = 1\nextends = ["base.toml"]\n', {"base.toml": PACKAGE_ASSIGN})
    graph = GraphBuilder().module("products.billing.logic").graph

    sources = [
        {name: source for name, _, source in labels_of(config, graph, tmp_path).explain("products.billing.logic")}[
            "package"
        ]
        for config in (inline, split)
    ]

    assert inline.policy_hash == split.policy_hash
    assert ["base.toml" in source for source in sources] == [False, True]


@pytest.mark.parametrize(
    ("module", "package"),
    [
        ("bin.build", "bin"),
        ("tools.hogli.main", "tools-hogli"),
        ("tools.loose", "tools"),
        ("manage", "root"),
        ("scripts.new_tool", "unknown"),
    ],
)
def test_the_posthog_preset_gives_every_first_party_file_a_package_or_unknown(
    tmp_path: Path, module: str, package: str
) -> None:
    config = shape_config(tmp_path, "posthog")
    charge = "products.billing.backend.logic.charge"
    graph = (
        GraphBuilder()
        .module(module, "products.billing.backend.logic")
        .symbol(charge, "def")
        .edge("import", module, charge)
        .graph
    )

    assert render(labels_of(config, graph, tmp_path).field_value(module, "package")) == package
    run = engine_of(config, native_graph(graph), tmp_path).evaluate().runs["public-surface"]
    # A folder no assignment claims is not clean: its edge into a product is incomplete, not passed.
    if package == "unknown":
        assert ([f.identity for f in run.findings], [item.key for item in run.incomplete]) == (
            [],
            [f"{module}|import|{charge}"],
        )
    else:
        assert ([f.identity for f in run.findings], run.incomplete) == ([(charge, module, "import")], [])


def test_an_owner_field_on_symbols_gives_a_module_no_owners(tmp_path: Path) -> None:
    config = config_from(tmp_path, CONFIG + '\n[roles]\nowner = "silo"\n', {"CODEOWNERS": CODEOWNERS})
    modules = {"posthog.models.team": "posthog/models/team.py"}
    found = ModuleOwners(config, modules, ProviderRunner(config.providers.values(), DirectoryFiles(tmp_path)))
    assert found.of_module("posthog.models.team") == ()
