"""The four repo shapes from the design: one engine, four ways to draw boundaries."""

from __future__ import annotations

import datetime
from pathlib import Path
from typing import Any

import pytest

from core.support import Repo
from hoglint.model import Context, Graph, Resolution
from hoglint.rules.engine import Engine, RunResult
from hoglint.source import GraphSource

from rules.support import GraphBuilder, native_graph, shape_config


def run_shape(tmp_path: Path, name: str, graph: Graph, files: dict[str, str] | None = None) -> RunResult:
    config = shape_config(tmp_path, name, files)
    return Engine(config, native_graph(graph), tmp_path, today=datetime.date(2026, 11, 9)).evaluate()


def found(result: RunResult, rule: str) -> list[tuple[str, ...]]:
    return sorted(f.identity for f in result.runs[rule].findings)


def test_posthog_preset_products_zones_exports_and_isolated(tmp_path: Path) -> None:
    graph = (
        GraphBuilder()
        .package("products.billing.backend.facade")
        .module(
            "products.billing.backend.facade.api",
            "products.billing.backend.logic",
            "products.billing.backend.models",
            "products.billing.backend.presentation.views",
            "products.alerts.backend.logic",
            "products.alerts.backend.presentation.views",
            "products.access_control.backend.logic",
            "posthog.api.thing",
            "posthog.egress.client",
            "packages.owners_yaml.resolver",
        )
        .symbol("products.billing.backend.models.Invoice", "model", abstract="false")
        .symbol("products.billing.backend.logic.charge", "def")
        .edge("import", "products.billing.backend.facade.api", "products.billing.backend.logic.charge")
        # alerts goes through billing's facade: fine. Its presentation reaching billing's logic is not.
        .edge("import", "products.alerts.backend.logic", "products.billing.backend.facade.api")
        .edge("import", "products.alerts.backend.presentation.views", "products.billing.backend.logic.charge")
        .edge(
            "reference",
            "products.alerts.backend.logic",
            "products.billing.backend.models.Invoice",
            shape="write",
            detail="save",
        )
        .edge("import", "products.access_control.backend.logic", "products.alerts.backend.logic")
        .edge("import", "posthog.egress.client", "products.billing.backend.facade.api")
        .edge("import", "packages.owners_yaml.resolver", "django.db", resolution=Resolution.EXTERNAL)
        .edge("import", "posthog.api.thing", "products.billing.backend.logic.charge", contexts=(Context.TEST,))
        .graph
    )
    result = run_shape(tmp_path, "posthog", graph)
    assert found(result, "public-surface") == [
        ("products.alerts.backend.logic", "products.access_control.backend.logic", "import"),
        ("products.billing.backend.logic.charge", "products.alerts.backend.presentation.views", "import"),
        ("products.billing.backend.models.Invoice", "products.alerts.backend.logic", "reference"),
    ]
    # A core source naming a product object is core-internals', tests included (D139).
    assert found(result, "core-internals") == [("products.billing.backend.logic.charge", "posthog.api.thing", "import")]
    assert found(result, "presentation-uses-facade") == [
        ("products.alerts.backend.presentation.views", "products.billing.backend.logic")
    ]
    # The model came in past billing's export: the coupling is public-surface's row above (A5).
    assert found(result, "model-crossings") == []
    assert found(result, "foundation-direction") == [("access_control", "alerts")]
    assert found(result, "infrastructure-direction") == [("egress", "billing")]
    assert found(result, "leaves-stay-leaves") == [("packages.owners_yaml.resolver", "django.db")]
    # New debt alone does not forbid Isolated (D108): no product narrows its contract-check inputs,
    # and the presentation row runs between two products, so it counts for neither.
    assert result.levels["isolated"].passing == ["access_control", "alerts", "billing"]


def test_saleor_one_package_from_two_trees_and_a_cross_layer(tmp_path: Path) -> None:
    graph = (
        GraphBuilder()
        .module(
            "saleor.order.utils",
            "saleor.graphql.order.types",
            "saleor.graphql.core.scalars",
            "saleor.core.development.fake",
        )
        .module("saleor.checkout.views", "saleor.core.management.commands.populatedb")
        .edge("import", "saleor.order.utils", "saleor.graphql.order.types")
        .edge("import", "saleor.checkout.views", "saleor.core.development.fake")
        .edge("import", "saleor.core.management.commands.populatedb", "saleor.core.development.fake")
        .edge("import", "saleor.checkout.views", "saleor.order.utils", contexts=(Context.FUNCTION_LOCAL,))
        .graph
    )
    result = run_shape(tmp_path, "saleor", graph)
    labeler = result.labeler
    assert labeler.field_value("saleor.graphql.order.types", None, "package")[0].data == "order"
    assert found(result, "domain-not-graphql") == [("saleor.order.utils", "saleor.graphql.order.types")]
    assert found(result, "dev-only") == [("saleor.checkout.views", "saleor.core.development.fake")]
    assert found(result, "top-level-imports") == [("saleor.checkout.views", "saleor.order.utils")]


def test_zulip_layers_without_packages(tmp_path: Path) -> None:
    send = "zerver.tornado.django_api.send_event_on_commit"
    graph = (
        GraphBuilder()
        .module(
            "zerver.models.users",
            "zerver.lib.users",
            "zerver.actions.users",
            "zerver.views.users",
            "zerver.tornado.django_api",
        )
        .symbol(send, "def")
        .edge("import", "zerver.models.users", "zerver.lib.users")
        .edge("import", "zerver.views.users", "zerver.lib.users")
        .edge("reference", "zerver.lib.users", send, use="call", scope="notify")
        .edge("reference", "zerver.actions.users", send, use="call", scope="do_change")
        .graph
    )
    result = run_shape(tmp_path, "zulip", graph)
    assert found(result, "layer-order") == [("zerver.models.users", "zerver.lib.users")]
    assert found(result, "send-event-from-actions") == [(send, "zerver.lib.users", "notify", "reference")]


def test_sentry_silo_from_decorators_and_owners_from_codeowners(tmp_path: Path) -> None:
    graph = (
        GraphBuilder()
        .module("sentry.models.project", "sentry.users.models.user", "sentry.db.models.base")
        .symbol("sentry.models.project.Project")
        .symbol("sentry.users.models.user.User")
        .symbol("sentry.models.project.Mystery")
        .edge(
            "inherit",
            "sentry.models.project",
            "django.db.models.Model",
            resolution=Resolution.EXTERNAL,
            attrs=(("class", "Project"),),
        )
        .edge(
            "inherit",
            "sentry.users.models.user",
            "django.db.models.Model",
            resolution=Resolution.EXTERNAL,
            attrs=(("class", "User"),),
        )
        .edge(
            "inherit",
            "sentry.models.project",
            "django.db.models.Model",
            resolution=Resolution.EXTERNAL,
            attrs=(("class", "Mystery"),),
        )
        .edge(
            "decorate",
            "sentry.models.project",
            "sentry.db.models.base.cell_silo_model",
            attrs=(("decorated", "Project"),),
        )
        .edge(
            "decorate",
            "sentry.users.models.user",
            "sentry.db.models.base.control_silo_model",
            attrs=(("decorated", "User"),),
        )
        .edge("relation", "sentry.models.project", "sentry.users.models.user.User", scope="Project")
        .edge("relation", "sentry.models.project", "sentry.models.project.Project", scope="Mystery")
        .graph
    )
    for module in graph.modules:
        graph.modules[module] = "src/" + graph.modules[module]
    result = run_shape(tmp_path, "sentry", graph, {".github/CODEOWNERS": "/src/sentry/users/ @getsentry/accounts\n"})
    silo = found(result, "silo-relations")
    assert ("sentry.models.project.Project", "sentry.users.models.user.User") in silo
    mystery = [f for f in result.runs["silo-relations"].findings if f.identity[0] == "sentry.models.project.Mystery"]
    assert mystery
    assert mystery[0].unknown
    assert result.labeler.field_value("sentry.users.models.user", None, "owners")[0].data == frozenset(
        {"@getsentry/accounts"}
    )


def test_posthog_preset_seals_relations_between_packages_but_not_onto_a_third_party_app(tmp_path: Path) -> None:
    accessor = (("declaring_model", "posthog.models.user.User"), ("field", "groups"), ("accessor", "user_set"))
    graph = (
        GraphBuilder()
        .module("posthog.models.user", "products.billing.backend.models")
        .symbol("products.billing.backend.models.Invoice", "model", abstract="false")
        .edge(
            "reverse-accessor",
            "posthog.models.user",
            "django.contrib.auth.models.Group",
            resolution=Resolution.EXTERNAL,
            attrs=accessor,
        )
        .edge("reverse-accessor", "posthog.models.user", "products.billing.backend.models.Invoice", attrs=accessor)
        .graph
    )
    result = run_shape(tmp_path, "posthog", graph)
    assert found(result, "reverse-accessor") == [
        ("products.billing.backend.models.Invoice", "posthog.models.user.User", "groups", "user_set")
    ]


def test_posthog_preset_gives_only_migration_folders_the_migration_context(tmp_path: Path) -> None:
    config = shape_config(tmp_path, "posthog")
    migrations = {
        "posthog/migrations/0889_add_schema_models.py": True,
        "ee/migrations/0051_backfill.py": True,
        "posthog/session/migrations/0001_initial.py": True,
        "products/tasks/backend/migrations/0001_initial.py": True,
        "posthog/clickhouse/migrations/0001_initial.py": False,
        "posthog/async_migrations/migrations/0005_person.py": False,
        "posthog/rbac/migrations/rbac_team_migration.py": True,
        "posthog/models/team/team.py": False,
    }
    build = Repo({path: {} for path in migrations}).link(GraphSource.core_config(config)).build
    contexts = {scope.path: Context.MIGRATION in scope.base_contexts for scope in build.files}
    assert contexts == migrations


# (case, edges as (kind, source module, target, contexts), public-surface identities that stay)
PUBLIC_SURFACE_CASES = [
    (
        "a later use of an imported name is judged at its import",
        [
            ("import", "posthog.api.thing", "products.billing.backend.logic.charge", (Context.PROD,)),
            ("reference", "posthog.api.thing", "products.billing.backend.logic.charge", (Context.PROD,)),
        ],
        [("products.billing.backend.logic.charge", "posthog.api.thing", "import")],
    ),
    (
        "a use through an imported module is judged at the module's import",
        [
            ("import", "posthog.api.thing", "products.billing.backend.logic", (Context.PROD,)),
            ("reference", "posthog.api.thing", "products.billing.backend.logic.charge", (Context.PROD,)),
        ],
        [("products.billing.backend.logic", "posthog.api.thing", "import")],
    ),
    (
        "a Django or ClickHouse migration is frozen history; other migration folders are not",
        [
            (
                "import",
                "posthog.migrations.0001_initial",
                "products.billing.backend.logic.charge",
                (Context.MIGRATION,),
            ),
            (
                "import",
                "posthog.clickhouse.migrations.0001_initial",
                "products.billing.backend.logic.charge",
                (Context.PROD,),
            ),
            (
                "import",
                "posthog.rbac.migrations.rbac_team_migration",
                "products.billing.backend.logic.charge",
                (Context.PROD,),
            ),
        ],
        [("products.billing.backend.logic.charge", "posthog.rbac.migrations.rbac_team_migration", "import")],
    ),
    (
        "Django settings may name a product path as a string, not import it",
        [
            ("dotted-path", "posthog.settings.web", "products.billing.backend.logic.charge", (Context.PROD,)),
            ("import", "posthog.settings.web", "products.billing.backend.logic.charge", (Context.PROD,)),
        ],
        [("products.billing.backend.logic.charge", "posthog.settings.web", "import")],
    ),
    (
        "a core registration point may name a wiring location, other core code may not",
        [
            ("import", "posthog.temporal.schedule", "products.billing.backend.temporal.workflows.Run", (Context.PROD,)),
            ("import", "posthog.api.thing", "products.billing.backend.temporal.workflows.Run", (Context.PROD,)),
            ("import", "posthog.temporal.schedule", "products.billing.backend.logic.charge", (Context.PROD,)),
        ],
        [
            ("products.billing.backend.logic.charge", "posthog.temporal.schedule", "import"),
            ("products.billing.backend.temporal.workflows.Run", "posthog.api.thing", "import"),
        ],
    ),
    (
        "core production code may name a permanent interface; a test or a product may not",
        [
            ("import", "posthog.clickhouse.schema", "products.error_tracking.backend.sql.TABLE", (Context.PROD,)),
            ("import", "posthog.test.base", "products.error_tracking.backend.sql.TABLE", (Context.TEST,)),
            ("import", "products.billing.backend.logic", "products.error_tracking.backend.sql.TABLE", (Context.PROD,)),
        ],
        [
            ("products.error_tracking.backend.sql.TABLE", "posthog.test.base", "import"),
            ("products.error_tracking.backend.sql.TABLE", "products.billing.backend.logic", "import"),
        ],
    ),
    (
        "a test's patch target and import are judged; any other dotted path in a test is not",
        [
            (
                "dotted-path",
                "posthog.api.test.test_thing",
                "products.billing.backend.logic.charge",
                (Context.TEST,),
                (("role", "patch-target"),),
            ),
            # A patch target held in a constant, or a test's data: no role the producer can tell.
            ("dotted-path", "posthog.api.test.test_data", "products.billing.backend.logic.charge", (Context.TEST,)),
            ("import", "posthog.api.test.test_thing", "products.billing.backend.logic.charge", (Context.TEST,)),
            ("dotted-path", "posthog.api.thing", "products.billing.backend.logic.charge", (Context.PROD,)),
        ],
        [
            ("products.billing.backend.logic.charge", "posthog.api.test.test_thing", "dotted-path"),
            ("products.billing.backend.logic.charge", "posthog.api.test.test_thing", "import"),
            ("products.billing.backend.logic.charge", "posthog.api.thing", "dotted-path"),
        ],
    ),
    (
        "a viewset not yet in presentation/ may use an access-control mixin by name, nothing that inherits one",
        [
            (
                "import",
                "products.billing.backend.api.invoice",
                "products.access_control.backend.presentation.access_control.AccessControlViewSetMixin",
                (Context.PROD,),
            ),
            (
                "import",
                "products.billing.backend.api.invoice",
                "products.product_analytics.backend.presentation.insight.InsightViewSet",
                (Context.PROD,),
            ),
            (
                "import",
                "products.billing.backend.logic",
                "products.access_control.backend.presentation.access_control.AccessControlViewSetMixin",
                (Context.PROD,),
            ),
        ],
        [
            (
                "products.product_analytics.backend.presentation.insight.InsightViewSet",
                "products.billing.backend.api.invoice",
                "import",
            ),
            (
                "products.access_control.backend.presentation.access_control.AccessControlViewSetMixin",
                "products.billing.backend.logic",
                "import",
            ),
        ],
    ),
]


@pytest.mark.parametrize(("case", "edges", "expected"), PUBLIC_SURFACE_CASES, ids=[c[0] for c in PUBLIC_SURFACE_CASES])
def test_posthog_preset_public_surface(
    tmp_path: Path,
    case: str,
    edges: list[tuple[Any, ...]],
    expected: list[tuple[str, ...]],
) -> None:
    # Core sources naming a product object are core-internals', which takes the same allowances:
    # one rule owns each coupling, so the two rules' rows together are the crossings.
    builder = GraphBuilder().symbol("products.billing.backend.logic.charge", "def")
    for kind, src, target, contexts, *attrs in edges:
        builder.module(src, target.rpartition(".")[0]).edge(
            kind, src, target, contexts=contexts, attrs=attrs[0] if attrs else ()
        )
    result = run_shape(tmp_path, "posthog", builder.graph)
    assert sorted(found(result, "public-surface") + found(result, "core-internals")) == sorted(expected)


MIXIN = "products.access_control.backend.presentation.access_control.AccessControlViewSetMixin"
# (case, edges as (source module, origin, surface), presentation-uses-facade identities)
PRESENTATION_CASES = [
    (
        "an import through another product's facade lands on the facade",
        [
            (
                "products.alerts.backend.presentation.views",
                "products.billing.backend.logic.charge",
                "products.billing.backend.facade.api.charge",
            )
        ],
        [],
    ),
    (
        "another product's presentation is judged where the import lands",
        [
            (
                "products.alerts.backend.presentation.views",
                "products.billing.backend.logic.charge",
                "products.billing.backend.presentation.helpers.charge",
            )
        ],
        [("products.alerts.backend.presentation.views", "products.billing.backend.presentation.helpers")],
    ),
    (
        "the product's own presentation and an exported adapter are allowed",
        [
            (
                "products.alerts.backend.presentation.views",
                "products.alerts.backend.presentation.forms.Form",
                "products.alerts.backend.presentation.forms.Form",
            ),
            ("products.alerts.backend.presentation.views", MIXIN, MIXIN),
        ],
        [],
    ),
    (
        "the product's own internals stay a finding",
        [
            (
                "products.alerts.backend.presentation.views",
                "products.alerts.backend.logic.run",
                "products.alerts.backend.logic.run",
            )
        ],
        [("products.alerts.backend.presentation.views", "products.alerts.backend.logic")],
    ),
]


@pytest.mark.parametrize(("case", "edges", "expected"), PRESENTATION_CASES, ids=[c[0] for c in PRESENTATION_CASES])
def test_posthog_preset_presentation_uses_facade(
    tmp_path: Path, case: str, edges: list[tuple[str, str, str]], expected: list[tuple[str, ...]]
) -> None:
    builder = GraphBuilder()
    for src, origin, surface in edges:
        builder.module(src, origin.rpartition(".")[0], surface.rpartition(".")[0]).symbol(origin, "def")
        builder.edge("import", src, origin, surface)
    assert found(run_shape(tmp_path, "posthog", builder.graph), "presentation-uses-facade") == sorted(expected)


def test_posthog_preset_leaves_relations_onto_feature_flags_to_the_repo_test(tmp_path: Path) -> None:
    flag = "products.feature_flags.backend.models.FeatureFlag"
    graph = (
        GraphBuilder()
        .module("products.feature_flags.backend.models", "products.surveys.backend.models")
        .symbol(flag, "model", abstract="false")
        .edge("relation", "products.surveys.backend.models", flag, attrs=(("model", "Survey"), ("field", "flag")))
        .graph
    )
    result = run_shape(tmp_path, "posthog", graph)
    assert [rule for rule, spec in result.config.rules.items() if spec.classify] == []
    assert [f.rule for f in result.findings() if f.identity[0] == flag] == []


def test_posthog_preset_lets_a_model_cross_only_in_shapes_that_hold_no_instance(tmp_path: Path) -> None:
    invoice = "products.billing.backend.models.Invoice"
    shapes = [
        ("sender", ""),
        ("scalar-chain", "values_list"),
        ("annotation", ""),
        ("passed-as-class", "cast"),
        ("passed-as-class", "get_or_create_team_extension"),
        ("passed-as-class", "build"),
        ("instance-many", "filter"),
    ]
    builder = GraphBuilder().package("products.billing.backend.facade")
    builder.module("products.billing.backend.models", "products.billing.backend.facade.api", "posthog.api.thing")
    builder.symbol(invoice, "model", abstract="false")
    # Through the facade, which hands the model out: a use past the export would be public-surface's (A5).
    door = "products.billing.backend.facade.api.Invoice"
    for line, (shape, detail) in enumerate(shapes, start=1):
        builder.edge("reference", "posthog.api.thing", invoice, door, shape=shape, detail=detail, line=line)
    result = run_shape(tmp_path, "posthog", builder.graph)
    assert [f.identity[2] for f in result.runs["model-crossings"].findings] == [
        "passed-as-class(build)",
        "instance-many(filter)",
    ]


def test_posthog_preset_lists_installs_without_ledger_lines(tmp_path: Path) -> None:
    hook = "products.tasks.backend.facade.profiles.register_task_profiles"
    graph = (
        GraphBuilder()
        .module("products.tasks.backend.facade.profiles", "products.metrics.backend.task_profiles")
        .module("products.metrics.backend.test.test_profiles")
        .symbol(hook, "def")
        .edge("installs", "products.metrics.backend.task_profiles", hook)
        .edge(
            "installs",
            "products.metrics.backend.task_profiles",
            None,
            "self.family.register",
            line=2,
            resolution=Resolution.UNRESOLVED,
        )
        .edge(
            "installs",
            "products.metrics.backend.test.test_profiles",
            None,
            "module.register",
            line=3,
            resolution=Resolution.UNRESOLVED,
            contexts=(Context.TEST,),
        )
        .graph
    )
    result = run_shape(tmp_path, "posthog", graph)
    run = result.runs["installs"]
    assert list(run.findings) == []
    assert [item.subjects for item in run.incomplete] == [("products.metrics.backend.task_profiles",)]
    assert not result.config.rules["installs"].ledger
    assert "installs" not in result.config.levels["isolated"].requires


def test_posthog_preset_lets_test_support_and_dev_tools_import_test_code(tmp_path: Path) -> None:
    factories = "products.billing.backend.test.factories"
    sources = [
        "products.billing.backend.facade.testing",
        "products.warehouse_sources.backend.facade._access_control_base",
        "products.warehouse_sources.sources.sdk.testing",
        "posthog.management.commands.setup_test_environment",
        "posthog.management.commands.reset_test_clickhouse_db",
        "products.signals.eval.eval_scout_safety",
        "posthog.hogql.scripts.pbt_diagnostic",
        "products.cdp.backend.templates.helpers",
        "products.billing.backend.facade.api",
    ]
    builder = GraphBuilder().module(factories, *sources)
    for source in sources:
        builder.edge("import", source, factories)
    result = run_shape(tmp_path, "posthog", builder.graph)
    assert found(result, "prod-imports-test") == [
        ("products.billing.backend.facade.api", factories),
        ("products.cdp.backend.templates.helpers", factories),
    ]


def test_posthog_preset_leaves_named_dev_seeders_out_of_thin_commands(tmp_path: Path) -> None:
    models = "products.visual_review.backend.models"
    commands = "products.visual_review.backend.management.commands"
    graph = (
        GraphBuilder()
        .module(models, f"{commands}.seed_dummy_runs", f"{commands}.backfill_run_status", f"{commands}.seed_other")
        .edge("import", f"{commands}.seed_dummy_runs", models)
        .edge("import", f"{commands}.backfill_run_status", models)
        .edge("import", f"{commands}.seed_other", models)
        .graph
    )
    result = run_shape(tmp_path, "posthog", graph)
    # Only named files are seeders: a new file with the same prefix is not.
    assert found(result, "thin-commands") == [
        (f"{commands}.backfill_run_status", models),
        (f"{commands}.seed_other", models),
    ]


def test_posthog_preset_keeps_orm_independent_to_models(tmp_path: Path) -> None:
    graph = (
        GraphBuilder()
        .module(
            "posthog.egress.github.transport", "posthog.egress.test.test_transport", "products.billing.backend.models"
        )
        .symbol("products.billing.backend.models.Invoice", "model", abstract="false")
        .edge(
            "exposes",
            "posthog.egress.github.transport",
            "typing.Any",
            resolution=Resolution.EXTERNAL,
            attrs=(("callable", "github_request"), ("slot", "param:kwargs")),
        )
        .edge(
            "exposes",
            "posthog.egress.github.transport",
            "products.billing.backend.models.Invoice",
            attrs=(("callable", "charge"), ("slot", "param:invoice")),
            line=2,
        )
        .edge(
            "exposes",
            "posthog.egress.test.test_transport",
            "typing.Any",
            resolution=Resolution.EXTERNAL,
            attrs=(("callable", "fake"), ("slot", "param:kwargs")),
            contexts=(Context.TEST,),
            line=3,
        )
        .graph
    )
    result = run_shape(tmp_path, "posthog", graph)
    run = result.runs["orm-independent"]
    assert [f.identity for f in run.findings] == [
        ("posthog.egress.github.transport", "charge", "param:invoice", "products.billing.backend.models.Invoice")
    ]
    assert [item.subjects[0] for item in run.incomplete] == ["posthog.egress.github.transport"]


def test_posthog_preset_leaves_receivers_in_tests_out_of_receiver_direction(tmp_path: Path) -> None:
    tile = "products.dashboards.backend.models.DashboardTile"
    graph = (
        GraphBuilder()
        .module("products.dashboards.backend.models", "posthog.models.remote_config", "posthog.api.test.test_dashboard")
        .symbol(tile, "model", abstract="false")
        .edge("signal", "posthog.models.remote_config", tile)
        .edge("signal", "posthog.api.test.test_dashboard", tile, contexts=(Context.TEST,), line=2)
        .graph
    )
    result = run_shape(tmp_path, "posthog", graph)
    assert found(result, "receiver-direction") == [(tile, "core", "posthog.models.remote_config")]


def test_posthog_preset_splits_offered_rows_from_the_others(tmp_path: Path) -> None:
    # One rule owns each coupling: facade-bypass keeps what an export offers, the rules that judge
    # a name keep the rest. A query on a model the facade exports is still a coupling, so the
    # use-shape rules filter nothing by offer.
    config = shape_config(tmp_path, "posthog")
    offered = {name: rule.offered for name, rule in config.rules.items() if rule.offered is not None}
    assert offered == {"facade-bypass": True, "public-surface": False, "core-internals": False}
