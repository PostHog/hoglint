"""`relation`, `reverse-accessor` and FK `model-label` edges, plus model and app symbol facts."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from hoglint.core.harness import Output, each_item, failure_edge
from hoglint.core.memo import ItemOutput, Items, TracedQuery
from hoglint.model import LANGUAGE_PYTHON, Context, Edge, EntityId, Resolution, Site, flag
from hoglint.packs.django.apps import AppRegistry
from hoglint.packs.django.models import LabelRef, ModelEntry, ModelRegistry, Relation, RelationBuilder
from hoglint.plugins import SymbolFacts

RELATIONS_PRODUCER = "django.relations@1"
PROD = frozenset({Context.PROD})
# The `kind` facts of the model and app symbols.
MODEL_KIND = "model"
APP_KIND = "django-app"


class ModelFacts(Items):
    """Emit models first and keep the first app at each remaining name.

    The registry has already folded duplicate model declarations. Positions
    and Meta fields outside the public symbol do not affect this step.
    """

    def __init__(self, registry: ModelRegistry, apps: AppRegistry, databases: dict[str, frozenset[str]]) -> None:
        self.models = {str(k): v for k, v in dict.items(registry.models)}
        self.apps = apps.apps
        self.databases = databases
        self.out: dict[str, dict[str, str]] = {}
        self.read = TracedQuery(registry.reader.tracer, "django.symbol-input", self.source, plain=True)
        self.read.answer_reads()
        registry.reader.tracer.publish(
            ("django.symbol-input",), lambda: [(key, self.source(key)) for key in self.keys()]
        )

    def keys(self) -> list[str]:
        return [*("m/" + key for key in self.models), *("a/" + str(i) for i in range(len(self.apps)))]

    def source(self, key: str) -> Any:
        if key.startswith("m/"):
            entry = self.models[key[2:]]
            return entry.app_label, entry.label, entry.abstract, entry.proxy, str(entry.concrete), entry.path
        app = self.apps[int(key[2:])]
        aliases = self.databases.get(app.label)
        return app.name, app.label, app.entry, app.known, app.config, None if aliases is None else sorted(aliases)

    def run_item(self, key: str) -> ItemOutput:
        if key.startswith("m/"):
            app_label, label, abstract, proxy, concrete, path = self.read(key)
            name = key[2:]
            facts = {
                "kind": MODEL_KIND,
                "app_label": app_label,
                "label": label,
                "abstract": flag(abstract),
                "proxy": flag(proxy),
                "concrete": concrete,
                "path": path,
            }
        else:
            name, label, entry, known, config, aliases = self.read(key)
            facts = {"kind": APP_KIND, "label": label, "entry": entry, "known": flag(known)}
            if config is not None:
                facts["config"] = config
            if aliases is not None:
                facts["databases"] = ",".join(aliases)
        return ItemOutput([], [name, facts])

    def take(self, key: str, data: Any) -> None:
        self.out.setdefault(*data)

    def finish(self) -> Iterable[SymbolFacts]:
        return (SymbolFacts(self.out),)


class RelationEdges:
    def __init__(self, registry: ModelRegistry, builder: RelationBuilder, module_path: dict[str, str]) -> None:
        self.registry = registry
        self.builder = builder
        self.module_path = module_path

    def target(self, relation: Relation) -> tuple[tuple[EntityId, ...], Resolution]:
        if not relation.resolved:
            return (), Resolution.UNRESOLVED
        name = relation.concrete_target.rpartition(".")[2]
        entity = EntityId(LANGUAGE_PYTHON, relation.target_module, name)
        return (entity,), self.registry.reader.first_party.resolution(relation.target_module)

    @staticmethod
    def site(relation: Relation) -> Site:
        module, _, name = relation.model.rpartition(".")
        own_line = relation.declared_in == module and relation.declared_line
        return Site(relation.model_path, module, name, relation.declared_line if own_line else relation.model_line)

    def relation_edge(self, relation: Relation) -> Edge:
        targets, resolution = self.target(relation)
        return Edge(
            kind="relation",
            site=self.site(relation),
            surface=relation.target_surface,
            targets=targets,
            resolution=resolution,
            contexts=PROD,
            producer=RELATIONS_PRODUCER,
            shape=relation.kind,
            attrs=relation.attrs(),
        )

    def accessor_edge(self, relation: Relation) -> Edge | None:
        """The accessor a relation adds to its target. Inherited parent fields add none of their own."""
        if relation.from_concrete_parent or relation.sealed:
            return None
        if relation.accessor_name is None and not relation.hidden:
            return None
        accessor = f"query:{relation.query_name}" if relation.hidden else str(relation.accessor_name)
        targets, resolution = self.target(relation)
        return Edge(
            kind="reverse-accessor",
            site=self.site(relation),
            surface=accessor,
            targets=targets,
            resolution=resolution,
            contexts=PROD,
            producer=RELATIONS_PRODUCER,
            shape=relation.kind,
            shape_detail=accessor,
            attrs=(
                ("model", relation.model),
                ("model_label", relation.model_label),
                ("field", relation.field),
                ("declaring_model", relation.declaring_model),
                ("target_label", relation.target_label or ""),
                ("accessor", accessor),
            ),
        )

    def label_edges(self) -> list[Edge]:
        out = []
        for ref in self.builder.label_refs.values():
            if ref.target is None:
                targets: tuple[EntityId, ...] = ()
                resolution = Resolution.UNRESOLVED
            else:
                targets = (ref.target,)
                resolution = self.registry.reader.first_party.resolution(ref.target.module)
            site = Site(self.module_path.get(ref.module, ""), ref.module, ref.owner, ref.line)
            out.append(
                Edge(
                    kind="model-label",
                    site=site,
                    surface=ref.surface,
                    targets=targets,
                    resolution=resolution,
                    contexts=PROD,
                    producer=RELATIONS_PRODUCER,
                    shape="fk-target",
                    attrs=(("field", ref.field),),
                )
            )
        return out

    def model_edges(self, entry: ModelEntry) -> list[Edge]:
        out: list[Edge] = []
        for relation in self.builder.model_relations(entry):
            out.append(self.relation_edge(relation))
            accessor = self.accessor_edge(relation)
            if accessor is not None:
                out.append(accessor)
        return out

    @staticmethod
    def failure(entry: ModelEntry, error: Exception) -> Edge:
        site = Site(entry.path, entry.ref.module, entry.ref.symbol, entry.line)
        return failure_edge("relation", RELATIONS_PRODUCER, site, PROD, error)


class RelationItems(Items):
    """`django.relations` as one item per concrete model. The model-label edges come last, one
    per declaration in the order the items first named it: each item keeps the labels it names
    as its data."""

    def __init__(self, edges: RelationEdges) -> None:
        self.edges = edges
        self.models = {str(entry.ref): entry.ref for entry in edges.builder.concrete_entries()}
        self.refs: dict[tuple[str, str], LabelRef] = {}

    def keys(self) -> list[str]:
        return list(self.models)

    def run_item(self, key: str) -> ItemOutput:
        entry = self.edges.registry.models[self.models[key]]
        builder = self.edges.builder
        builder.label_refs = {}
        outputs = each_item([entry], self.edges.model_edges, self.edges.failure)
        return ItemOutput(list(outputs), [ref.data() for ref in builder.label_refs.values()])

    def take(self, key: str, data: Any) -> None:
        for value in data:
            ref = LabelRef.restore(value)
            self.refs.setdefault(ref.key, ref)

    def finish(self) -> Iterable[Output]:
        self.edges.builder.label_refs = self.refs
        return self.edges.label_edges()
