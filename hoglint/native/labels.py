"""The run's labels, read from the native evaluator (src/link/rules/labels.rs, D168).

The evaluator labels every graph module once and answers every label read: module fields from
its value columns, entity selectors and identities at the entities Python names, `explain` with
the source of each value, a level's groups, and each label set two ways with its sources. Python
holds no labeler of its own: it reads providers (`ProviderRunner`), hands their values over, and
words what comes back. `ModuleOwners` reads owners with no link, at report time (D12).
"""

from __future__ import annotations

import json
from array import array
from collections.abc import Callable, Mapping, Sequence
from functools import cached_property
from typing import Any, TypeVar

from hoglint.config.model import Config, KindSpec, LevelSpec
from hoglint.index import GraphIndex, Memo, index_of
from hoglint.labels import HANDOUT_ZONES, ProviderRunner, label_text, render
from hoglint.ledger.envelope import EngineError
from hoglint.model import Graph
from hoglint.native.bridge import engine_errors, import_module
from hoglint.native.plan import label_plan, provided_values, provider_value
from hoglint.rules.plan import identity_paths, selector_tree
from hoglint.selectors import NONE, UNKNOWN, Selector, State, Truth, Value

T = TypeVar("T")

# Why a field reads what `explain` shows, when no source sets it (`sources::ExplainedRow`).
UNSET_SOURCES = {
    "apart": "the files directly inside the directory read it apart",
    "failed": "provider failed",
    "domain": "inside the field's domain, but nothing sets it",
    "outside": "outside the field's domain",
}

# An entity as the evaluator reads it: (module, symbol, subject).
EntityName = tuple[str | None, str | None, str | None]


def source_text(why: str, source: str) -> str:
    """The source `explain` names for a field: the config entry that set it, else why it reads
    as it does."""
    return source if why == "label" else UNSET_SOURCES[why]


def value_of(config: Config, kind: str, items: list[str]) -> Value:
    """A value the evaluator gives as (type, items), as Python reads it."""
    if kind == "unknown":
        return UNKNOWN
    if kind == "none":
        return NONE
    if kind == "zone":
        return Value.known(items[0], config.zones.chain(items[0]))
    if kind == "set":
        return Value.known(frozenset(items))
    if kind == "bool":
        return Value.known(items[0] == "True")
    return Value.known(items[0])


def part_text(kind: str, text: str) -> str:
    """A candidate value as a conflict names it: its `repr`."""
    return repr(text) if kind == "text" else text


def conflict_message(what: str, entity: str, field: str, parts: list[tuple[str, str, str]]) -> str:
    """A label set two ways, in words: the entity, then each source that sets it."""
    if what == "zones":
        names = ", ".join(text for _, text, _ in parts)
        return f"{entity}: zones {names} all match; mark one `override = true`"
    if what == "kind":
        return f"{entity}: matches kinds {', '.join(text for _, text, _ in parts)}"
    sources = "; ".join(f"{part_text(kind, text)} from {source}" for kind, text, source in parts)
    return f"{entity}: field {field!r} set differently by {sources}"


def owners_of(value: Value) -> tuple[str, ...]:
    """A finding's owners from its owner field's value: the items of a known set, else none."""
    if value.state is State.KNOWN and isinstance(value.data, frozenset):
        return tuple(sorted(value.data))
    return ()


class NativeLabeler:
    """The labels of one run. The engine makes it before the rule context exists; the context
    hands itself over (`read_from`), and every read asks the context's evaluator, which labels
    every module once, when first asked."""

    def __init__(
        self, config: Config, graph: Graph, providers: ProviderRunner, index: GraphIndex | None = None
    ) -> None:
        self.config = config
        self.graph = graph
        self.index = index or index_of(graph)
        self.facts = self.index.facts
        self.path_to_module = self.index.path_to_module
        self.module_of_symbol = self.index.module_of_symbol
        self.providers = providers
        # Every label set two ways that the run met so far, worded; the engine raises them.
        self.conflicts: list[str] = []
        self.context: Any = None
        self.no_place: int = import_module().NO_PLACE
        self.module_ordinal = {module: at for at, module in enumerate(graph.modules)}
        self.value_columns: dict[str, tuple[list[Value], array[int]]] = {}
        self.owners = ModuleOwners(config, graph.modules, self.providers)

    def read_from(self, context: Any) -> None:
        """Reads every label from `context`'s evaluator (`NativeRuleContext`)."""
        self.context = context

    def answers(self) -> Any:
        """The evaluator, which answers every label read."""
        if self.context is None:
            raise EngineError("labels are read from the evaluator, and no rule context holds one yet")
        return self.context.evaluator

    def word(self, conflicts: list[tuple[str, str, str, list[tuple[str, str, str]]]]) -> None:
        """Records each label set two ways that the evaluator found or met, worded."""
        self.conflicts.extend(conflict_message(*conflict) for conflict in conflicts)

    def ask(self, call: Callable[..., tuple[T, Any]], *args: Any) -> T:
        """`call`, an evaluator call that reads labels, on `args`. The call gives back the labels
        set two ways that it met with its answer; the run keeps their union, so what one call
        meets does not depend on the calls before it (D253)."""
        with engine_errors():
            found, met = call(*args)
        self.word(met)
        return found

    def value_column(self, name: str) -> tuple[list[Value], array[int]]:
        found = self.value_columns.get(name)
        if found is None:
            with engine_errors():
                typed, places = self.answers().values(name)
            found = self.value_columns[name] = (
                [value_of(self.config, kind, items) for kind, items in typed],
                array("I", places),
            )
        return found

    def field_value(self, module: str, name: str) -> Value:
        """A module field's value on a module, as a rule reads it: a graph module's from the
        evaluator's column, any other module's (a directory without `__init__.py`) asked of it. A
        value that meets a provider conflict is asked of it too, so the conflict is met."""
        at = self.module_ordinal.get(module)
        if at is not None:
            values, places = self.value_column(name)
            if places[at] != self.no_place:
                return values[places[at]]
        [(kind, items)] = self.ask(self.answers().module_values, name, [module])
        return value_of(self.config, kind, items)

    def known_text(self, module: str, name: str) -> str | None:
        """A module field's value as text when it is known."""
        value = self.field_value(module, name)
        return label_text(value.data) if value.state is State.KNOWN else None

    def kind_members(self, spec: KindSpec) -> frozenset[str]:
        with engine_errors():
            return frozenset(self.answers().kind_members(spec.name))

    def unmatched_globs(self) -> set[tuple[str, int, int]]:
        """The policy path globs that match no graph module's path, as (list, entry, glob) places:
        list `match` or `except_paths` of an `[[assign]]`, `exports` or `zones` for their
        `paths`, entry and glob in the config's order."""
        with engine_errors():
            return set(self.answers().unmatched_globs())

    def level_groups(self, spec: LevelSpec) -> list[str]:
        """The groups a level judges, each named by its value's text (`label_text`)."""
        found = self.ask(self.answers().level_groups, list(self.config.levels).index(spec.name))
        return sorted({label_text(value_of(self.config, kind, items).data) for kind, items in found})

    def layout_roots(self, within: str) -> list[str]:
        """The roots `within` names among the graph's module paths, sorted."""
        with engine_errors():
            return self.answers().layout_roots(within)

    @cached_property
    def namespaces(self) -> dict[str, str]:
        """The directories without `__init__.py` that hold graph modules: dotted name ->
        directory."""
        with engine_errors():
            return dict(self.answers().namespace_directories())

    def entity_truths(self, selector: Selector, entities: Sequence[EntityName]) -> list[Truth]:
        """An entity selector's truth at each (module, symbol, subject), read as the evaluator's
        entity rules read it."""
        if not entities:
            return []
        found = self.ask(self.answers().entity_truths, json.dumps(selector_tree(selector)), list(entities))
        return [Truth(name) for name in found]

    def entity_identities(self, columns: tuple[str, ...], entities: Sequence[EntityName]) -> list[tuple[str, ...]]:
        """Each entity's identity columns, rendered as a finding's identity."""
        if not entities:
            return []
        found = self.ask(self.answers().entity_identities, identity_paths(columns), list(entities))
        return [tuple(row) for row in found]

    def explain(self, module: str) -> list[tuple[str, str, str]]:
        """(field, value, source) for every module field of a module, the zones it hands out
        names from when it is an export module, and its registry: what a rule row reads of the
        module. The evaluator gives each value and its source; providers are read now."""
        provided = provided_values(self.config, self.providers, self.graph.modules.get(module))
        rows, handout, registry = self.ask(self.answers().explain_labels, module, json.dumps(provided))
        config = self.config
        out = [
            (name, render(value_of(config, kind, items)), source_text(why, source))
            for name, (kind, items), why, source in rows
        ]
        if handout is not None:
            out.append((HANDOUT_ZONES, render(value_of(config, *handout)), "hand-outs"))
        if registry is not None:
            name, lifecycle = registry
            out.append(("registry", name, "registries"))
            out.append(("lifecycle", render(value_of(config, *lifecycle)), f"registries.{name}.lifecycle"))
        return out


class ModuleOwners:
    """A module's owners: the items of its `[roles] owner` field, a set (D12: read when shown,
    never stored). The labels of paths (`PathLabels`) compute the field on the module's path from
    the config and what the providers give that path, with no link, so a stored summary reads them
    as a run does. Each module is read once, when a finding of it is shown."""

    def __init__(
        self,
        config: Config,
        modules: Mapping[str, str],
        providers: ProviderRunner | Callable[[], ProviderRunner],
        *,
        fallback: ModuleOwners | None = None,
    ) -> None:
        self.config = config
        self.field = config.roles.owner
        self.modules = modules
        self._providers = providers
        self.fallback = fallback
        self.of_module = Memo(self.find)

    def for_modules(self, names: set[str]) -> ModuleOwners:
        # A namespace with no path takes its label from all of its descendants.
        if not names.issubset(self.modules):
            return self
        paths = {name: self.modules[name] for name in names}
        return ModuleOwners(self.config, paths, lambda: self.providers, fallback=self)

    @cached_property
    def providers(self) -> ProviderRunner:
        return self._providers if isinstance(self._providers, ProviderRunner) else self._providers()

    @cached_property
    def labels(self) -> Any:
        modules = list(self.modules)
        with engine_errors():
            return import_module().PathLabels(
                label_plan(self.config), modules, [self.modules[name] for name in modules]
            )

    def find(self, owner: str | None) -> tuple[str, ...]:
        """The owners of a finding whose owner module is `owner` (empty for none)."""
        if not self.field or not owner:
            return ()
        # A module has no value of a field on symbols: the module shows no owners.
        if self.config.fields[self.field].on == "symbol":
            return ()
        path = self.modules.get(owner)
        if path is None and self.fallback is not None:
            return self.fallback.of_module(owner)
        given = self.providers.values(path).get(self.field) if path is not None else None
        provided = provider_value(self.config.fields[self.field], given)
        with engine_errors():
            kind, items = self.labels.label(self.field, owner, json.dumps(provided))
        return owners_of(value_of(self.config, kind, items))
