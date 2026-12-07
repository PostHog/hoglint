"""The Django pack: every Django-specific producer, run over one snapshot into a pack sink."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from hoglint.core.harness import Output, ProducerPlan, ProducerStep
from hoglint.core.memo import ItemOutput, ItemRun, Items, TracedQuery
from hoglint.core.sites import FileScope
from hoglint.facts import FactNeeds
from hoglint.ledger.cache import PACKS
from hoglint.ledger.store import cache_root
from hoglint.model import Edge
from hoglint.native.graph import NativeSink
from hoglint.packs.django.app_setup import APP_SETUP_PRODUCER, AppSetupImports
from hoglint.packs.django.apps import AppReader, AppRegistry
from hoglint.packs.django.config import ALLOWED_KEYS, SECTION, DjangoPackConfig, hook_problems
from hoglint.packs.django.installs import INSTALLS_PRODUCER, InstallsItems, InstallsProducer
from hoglint.packs.django.loaders import (
    AUTODISCOVERED_PRODUCER,
    LOADS_PRODUCER,
    AppLoads,
    AutodiscoveredImports,
    TaskLoads,
)
from hoglint.packs.django.migrations import (
    MIGRATION_PRODUCER,
    AliasProjection,
    MigrationEdges,
    MigrationReader,
    SummaryCache,
)
from hoglint.packs.django.models import ModelItems, ModelRegistry, RelationBuilder
from hoglint.packs.django.native_uses import NativeUses
from hoglint.packs.django.relations import (
    APP_KIND,
    MODEL_KIND,
    RELATIONS_PRODUCER,
    ModelFacts,
    RelationEdges,
    RelationItems,
)
from hoglint.packs.django.setting_loads import LOADER_NAMES, LOADERS, SETTING_LOADS_PRODUCER, SettingLoads
from hoglint.packs.django.setting_names import SETTINGS_PRODUCER, SettingNames
from hoglint.packs.django.signals import SIGNALS_PRODUCER, SignalItems, SignalProducer, SignalValues
from hoglint.packs.django.uses import GET_MODEL_PRODUCER, USES_PRODUCER, GetModelItems, GetModelProducer
from hoglint.plugins import PackReader, PackSink, ProducerFailure, Refinement

APPS_PRODUCER = "django.apps@1"
MODELS_PRODUCER = "django.models@1"
SYMBOLS_PRODUCER = "django.symbols@1"
MODEL_KINDS = frozenset({"relation", "reverse-accessor", "model-label", "reference", "signal"})
USES_KINDS = frozenset({"reference"})
EDGE_KINDS = frozenset({*MODEL_KINDS, "migration-parent", "installs", "loads"})
# Core kinds the steps refine: the settings steps name each dotted path's setting, and the
# installs, app setup and autodiscovery steps mark the imports that run.
REFINED_KINDS = frozenset({"dotted-path", "import"})
FACT_NEEDS = FactNeeds(
    kinds=frozenset({"imports", "defs", "assigns", "binds", "refs", "derived", "uses", "calls", "callees", "mentions"}),
    watch_callees=frozenset({"get_model", "setdefault", "append", "connect", "autodiscover_tasks", *LOADER_NAMES}),
    watch_mentions=frozenset({"autodiscover_tasks"}),
    watch_aliased=LOADERS,
)


class NoModels(LookupError):
    """No first-party model found: the registry read nothing, which is never a clean answer."""


class AppItems(Items):
    """`django.apps`: the app registry as one fold. The files later steps scan come after it."""

    def __init__(self, run: DjangoRun) -> None:
        self.run = run

    def folds(self) -> list[str]:
        return ["apps"]

    def run_item(self, key: str) -> ItemOutput:
        return ItemOutput([], AppReader(self.run.reader).read(self.run.config).data())

    def take(self, key: str, data: Any) -> None:
        self.run.apps = AppRegistry.restore(data, self.run.reader.tracer)
        self.run.apps.answer_reads()

    def finish(self) -> Iterable[Output]:
        self.run.files = self.run.scan_files()
        return ()


class ModelStepItems(ModelItems):
    """Model discovery of a run: no model at all fails the step, an unread class fails the
    producer while the other models count."""

    def __init__(self, run: DjangoRun) -> None:
        assert run.registry is not None
        super().__init__(run.registry, run.files)
        self.run = run

    def finish(self) -> Iterable[Output]:
        self.registry.answer_reads()
        if not self.registry.models:
            raise NoModels("no first-party model found")
        failures = self.registry.failures
        if failures:
            reason = f"{len(failures)} classes unread, first {failures[0]}"
            self.run.sink.fail(MODELS_PRODUCER, ProducerFailure(reason, MODEL_KINDS))
        return ()


class MigrationItems(Items):
    """`django.migrations`: the migration graph as one fold; its data is the database aliases
    per app, which the symbols read."""

    def __init__(self, run: DjangoRun) -> None:
        self.run = run
        self.routing = TracedQuery(run.reader.tracer, AliasProjection.ROUTING, self.routes, plain=True)
        self.routing.answer_reads()

    def routes(self, path: str) -> object:
        """The routes of the routing file, the one `path` names in the config."""
        return sorted(AliasProjection(self.run.repo_root, self.run.config.routing).route.items())

    def folds(self) -> list[str]:
        return ["graph"]

    def run_item(self, key: str) -> ItemOutput:
        run = self.run
        assert run.apps is not None
        projection = AliasProjection(run.repo_root, run.config.routing)
        if run.config.routing is not None:
            self.routing.note(str(run.config.routing.path))
        cache = SummaryCache(cache_root() / PACKS)
        graph = MigrationReader(run.reader, run.apps, run.config, cache).read(projection)
        aliases = {app: sorted(found) for app, found in graph.aliases.items()}
        return ItemOutput(list(MigrationEdges(graph).produce()), aliases)

    def take(self, key: str, data: Any) -> None:
        self.run.aliases = {app: frozenset(found) for app, found in data.items()}


class DjangoRun:
    """One run of the pack's producers. Each step stores what later steps read."""

    def __init__(self, reader: PackReader, config: DjangoPackConfig, repo_root: Path, sink: PackSink) -> None:
        self.reader = reader
        self.config = config
        self.repo_root = repo_root
        self.sink = sink
        self.files: list[FileScope] = []
        self.apps: AppRegistry | None = None
        self.registry: ModelRegistry | None = None
        self.aliases: dict[str, frozenset[str]] | None = None
        self.task_modules: set[str] = set()

    def scan_roots(self, apps: AppRegistry) -> tuple[str, ...]:
        """The configured roots, else the top-level packages of the first-party installed apps."""
        if self.config.scan_roots:
            return self.config.scan_roots
        first_party = self.reader.first_party
        return tuple(sorted({app.name.partition(".")[0] for app in apps.apps if first_party.contains(app.name)}))

    def scan_files(self) -> list[FileScope]:
        assert self.apps is not None
        roots = self.scan_roots(self.apps)
        return [
            scope
            for scope in self.reader.files
            if scope.record.get("status") == "ok"
            and self.reader.first_party.contains(scope.module)
            and any(scope.module == root or scope.module.startswith(root + ".") for root in roots)
        ]

    def read_apps(self) -> list[Edge]:
        """The app registry and the files to scan, outside a plan (tests)."""
        self.apps = AppReader(self.reader).read(self.config)
        self.files = self.scan_files()
        return []

    def start_models(self) -> list[Edge]:
        assert self.apps is not None
        self.registry = ModelRegistry(self.reader, self.apps)
        return []

    def read_models(self) -> list[Edge]:
        """Model discovery outside a plan (tests)."""
        self.start_models()
        ItemRun(ModelStepItems(self), None).outputs()
        return []

    def use_edges(self) -> Sequence[Output]:
        """The link judges the uses (D49)."""
        assert self.registry is not None
        assert isinstance(self.sink, NativeSink)
        return NativeUses(self.reader, self.registry, self.sink).produce(self.files, USES_KINDS)

    def relation_items(self) -> RelationItems:
        assert self.registry is not None
        builder = RelationBuilder(self.registry, self.config)
        return RelationItems(RelationEdges(self.registry, builder, self.reader.index.path_of))

    def get_model_items(self) -> GetModelItems:
        assert self.registry is not None
        return GetModelItems(GetModelProducer(self.reader, self.registry), self.files)

    def signal_items(self) -> SignalItems:
        assert self.registry is not None
        return SignalItems(SignalProducer(self.reader, self.registry, self.config), self.files)

    def installs_items(self) -> InstallsItems:
        signals = SignalValues(self.reader, self.config.signal_bases)
        producer = InstallsProducer(
            self.reader, self.config.hooks, self.config.hook_callables, self.config.hook_model_labels, self.registry
        )
        return InstallsItems(producer, signals, self.files)

    def load_edges(self) -> list[Edge]:
        """The loads of Django and Celery. What hoglint cannot read fails the producer, since a
        failure is what reaches every rule and group: an installed app whose name it cannot read
        (its models, admin and task modules are unknown), and a Celery autodiscovery it cannot
        read (its edge has no target)."""
        assert self.apps is not None
        tasks = TaskLoads(self.reader, self.apps).produce()
        self.task_modules = {str(edge.target) for edge in tasks if edge.target is not None}
        reasons: list[str] = []
        unnamed = [app.entry for app in self.apps.apps if not app.name_read]
        if unnamed:
            reasons.append(f"{len(unnamed)} installed apps have a name hoglint cannot read, first {unnamed[0]}")
        unread = [edge.site for edge in tasks if not edge.targets]
        if unread:
            first = f"{unread[0].path}:{unread[0].line}"
            reasons.append(
                f"{len(unread)} autodiscover_tasks uses hoglint cannot read (a package list, a related_name that"
                f" is not one literal module name, the method named off a call or imported, or an app name), first {first}"
            )
        if reasons:
            self.sink.fail(LOADS_PRODUCER, ProducerFailure("; ".join(reasons), frozenset({"loads"})))
        return [*AppLoads(self.reader, self.apps).produce(), *tasks]

    def setting_names(self) -> list[Refinement]:
        assert self.apps is not None
        return SettingNames(self.reader, self.apps.settings_modules).produce()

    def setting_loads(self) -> list[Edge]:
        assert self.apps is not None
        return SettingLoads(self.reader, self.apps.settings_modules).produce()

    def app_setup_imports(self) -> list[Refinement]:
        assert self.apps is not None
        return AppSetupImports(self.reader, self.apps).produce()

    def autodiscovered_imports(self) -> list[Refinement]:
        assert self.apps is not None
        return AutodiscoveredImports(self.reader, self.apps, self.task_modules).produce()

    def symbols(self) -> list[Edge]:
        """Model and app symbols. Rules on model edges read them through `dst.kind`, so a failure
        here makes those edge kinds incomplete."""
        assert self.registry is not None
        assert self.apps is not None
        assert self.aliases is not None
        self.sink.add_symbols(ModelFacts(self.registry, self.apps).symbols(self.aliases))
        return []

    def plan(self) -> ProducerPlan:
        return ProducerPlan(
            [
                ProducerStep(APPS_PRODUCER, frozenset(), items=lambda: AppItems(self), stored=False),
                ProducerStep(
                    MODELS_PRODUCER,
                    MODEL_KINDS,
                    self.start_models,
                    (APPS_PRODUCER,),
                    items=lambda: ModelStepItems(self),
                ),
                ProducerStep(
                    MIGRATION_PRODUCER,
                    frozenset({"migration-parent"}),
                    after=(APPS_PRODUCER,),
                    items=lambda: MigrationItems(self),
                ),
                ProducerStep(
                    RELATIONS_PRODUCER,
                    frozenset({"relation", "reverse-accessor", "model-label"}),
                    after=(MODELS_PRODUCER,),
                    items=self.relation_items,
                    stored=False,
                ),
                ProducerStep(USES_PRODUCER, USES_KINDS, self.use_edges, (MODELS_PRODUCER,)),
                ProducerStep(
                    GET_MODEL_PRODUCER,
                    frozenset({"model-label"}),
                    after=(MODELS_PRODUCER,),
                    items=self.get_model_items,
                    stored=False,
                ),
                ProducerStep(
                    SIGNALS_PRODUCER, frozenset({"signal"}), after=(MODELS_PRODUCER,), items=self.signal_items
                ),
                # It refines the import edges that run when a handed callable runs (`hook_callback`).
                # A hook that names a model by label reads the model registry, so only then does the
                # step wait for the models, and fail with them.
                ProducerStep(
                    INSTALLS_PRODUCER,
                    frozenset({"installs", "import"}),
                    after=(APPS_PRODUCER, MODELS_PRODUCER) if self.config.hook_model_labels else (APPS_PRODUCER,),
                    items=self.installs_items,
                ),
                ProducerStep(LOADS_PRODUCER, frozenset({"loads"}), self.load_edges, (APPS_PRODUCER,)),
                ProducerStep(SETTINGS_PRODUCER, frozenset({"dotted-path"}), self.setting_names, (APPS_PRODUCER,)),
                # After the setting names, which refine only the edges core makes in settings modules.
                ProducerStep(
                    SETTING_LOADS_PRODUCER,
                    frozenset({"dotted-path"}),
                    self.setting_loads,
                    (APPS_PRODUCER, SETTINGS_PRODUCER),
                ),
                ProducerStep(APP_SETUP_PRODUCER, frozenset({"import"}), self.app_setup_imports, (APPS_PRODUCER,)),
                ProducerStep(
                    AUTODISCOVERED_PRODUCER,
                    frozenset({"import"}),
                    self.autodiscovered_imports,
                    (APPS_PRODUCER, LOADS_PRODUCER),
                ),
                ProducerStep(SYMBOLS_PRODUCER, MODEL_KINDS, self.symbols, (MODELS_PRODUCER, MIGRATION_PRODUCER)),
            ]
        )


class DjangoPack:
    """The `[django]` section's pack. Core reference edges must be in the graph first."""

    name = SECTION
    allowed_keys = ALLOWED_KEYS
    edge_kinds = EDGE_KINDS
    refined_kinds = REFINED_KINDS
    policy_file_keys = ("db_routing",)  # keys that name policy data files; see hoglint/ledger/envelope.py

    def fact_needs(self, section: Mapping[str, Any]) -> FactNeeds:
        """A declared hook's calls get `calls` rows, also under an import alias, so its `installs`
        edges record the callables they hand on."""
        names = frozenset(hook.rpartition(".")[2] for hook in DjangoPackConfig.from_section(section).hooks)
        return FACT_NEEDS | FactNeeds(watch_hooks=names)

    @staticmethod
    def section_problems(section: Mapping[str, Any]) -> list[str]:
        return hook_problems(section.get("hooks"))

    def path_modules(self, section: Mapping[str, Any]) -> tuple[str, ...]:
        """The settings modules: Django imports every dotted path a setting holds, wherever the
        string stands in the module."""
        return DjangoPackConfig.from_section(section).settings_modules

    def whole_modules(self, section: Mapping[str, Any]) -> tuple[str, ...]:
        """The settings modules: a list one of them hands another moves the setting name the
        pack writes on the other's edges."""
        return DjangoPackConfig.from_section(section).settings_modules

    def whole_symbol_kinds(self, section: Mapping[str, Any]) -> tuple[str, ...]:
        """The symbol facts the symbols step writes on every run from the settings and the app
        configs: an entry in a settings module moves the fact on a symbol in another file."""
        return (APP_KIND, MODEL_KIND)

    def produce(self, section: Mapping[str, Any], reader: PackReader, sink: PackSink, root: Path) -> None:
        self.run(reader, DjangoPackConfig.from_section(section), sink, root)

    @staticmethod
    def run(reader: PackReader, config: DjangoPackConfig, sink: PackSink, root: Path) -> None:
        DjangoRun(reader, config, root, sink).plan().run(sink, reader)


DJANGO_PACK = DjangoPack()
