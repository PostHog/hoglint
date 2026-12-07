"""The native engine's labeler: module labels read from the evaluator's columns.

The evaluator labels every graph module once (src/link/rules/labels.rs) and reports every label
set two ways (D44). So the native engine reads a module field's value and a module's registry
from its columns, and the Python label pass runs only to word a conflict and for `explain`.
"""

from __future__ import annotations

import json
from array import array
from typing import Any

from hoglint.config.model import KindSpec, LevelSpec
from hoglint.labels import HANDOUT_ZONES, Labeler, label_text, render
from hoglint.native.bridge import engine_errors, import_module
from hoglint.native.plan import provided_values
from hoglint.selectors import NONE, UNKNOWN, Value

# The source a value read from a column names: only `explain` shows sources, and it asks the
# Python label pass for them (`sourced`).
COLUMN_SOURCE = "evaluator"
REGISTRY_NAMES = frozenset({"registry", "lifecycle"})
# Why a field reads what `explain` shows, when no source sets it (`sources::ExplainedRow`).
UNSET_SOURCES = {
    "apart": "the files directly inside the directory read it apart",
    "failed": "provider failed",
    "domain": "inside the field's domain, but nothing sets it",
    "outside": "outside the field's domain",
}


def source_text(why: str, source: str) -> str:
    """The source `explain` names for a field: the config entry that set it, else why it reads
    as it does."""
    return source if why == "label" else UNSET_SOURCES[why]


class NativeLabeler(Labeler):
    """A Labeler that, once the rule context hands it the evaluator (`read_from`), reads module
    fields and registries of graph modules from the evaluator's columns. Symbol fields, fields a
    provider sets, modules outside the graph and a value that meets a provider conflict stay the
    Python labeler's."""

    evaluator: Any = None

    def read_from(self, evaluator: Any) -> None:
        self.evaluator = evaluator
        # A module's place in a column where the evaluator has no value for Python to take.
        self.no_place: int = import_module().NO_PLACE
        self.value_columns: dict[str, tuple[list[Value], array[int]]] = {}
        self.registry_places: array[int] | None = None
        self.registry_specs = list(self.config.registries.values())

    def value_of(self, kind: str, items: list[str]) -> Value:
        """A value of the evaluator's column as `Labeler.to_value` makes it."""
        if kind == "unknown":
            return UNKNOWN
        if kind == "none":
            return NONE
        if kind == "zone":
            return Value.known(items[0], self.config.zones.chain(items[0]))
        if kind == "set":
            return Value.known(frozenset(items))
        if kind == "bool":
            return Value.known(items[0] == "True")
        return Value.known(items[0])

    def value_column(self, name: str) -> tuple[list[Value], array[int]]:
        found = self.value_columns.get(name)
        if found is None:
            typed, places = self.evaluator.values(name)
            found = self.value_columns[name] = (
                [self.value_of(kind, items) for kind, items in typed],
                array("I", places),
            )
        return found

    def column_place(self, module: str | None, name: str) -> int | None:
        """The module's ordinal when the evaluator's column of field `name` answers for it."""
        if self.evaluator is None or module is None or name in self.provider_fields:
            return None
        if self.config.fields[name].on != "module":
            return None
        return self.module_ordinal.get(module)

    def field_value(
        self, module: str | None, symbol: str | None, name: str, sourced: bool = False
    ) -> tuple[Value, str]:
        at = None if sourced else self.column_place(module, name)
        if at is None:
            return super().field_value(module, symbol, name)
        values, places = self.value_column(name)
        place = places[at]
        if place == self.no_place:
            return super().field_value(module, symbol, name)
        return values[place], COLUMN_SOURCE

    def builtin(self, module: str | None, symbol: str | None, name: str, sourced: bool = False) -> Value:
        at = self.module_ordinal.get(module) if module is not None else None
        if name not in REGISTRY_NAMES or at is None or self.evaluator is None or sourced:
            return super().builtin(module, symbol, name)
        if self.registry_places is None:
            self.registry_places = array("I", self.evaluator.registries())
        place = self.registry_places[at]
        if place == self.no_place:
            return NONE
        spec = self.registry_specs[place]
        if name == "registry":
            return Value.known(spec.name)
        return Value.known(spec.lifecycle) if spec.lifecycle else NONE

    def explain(self, module: str) -> list[tuple[str, str, str]]:
        """(field, value, source) for every module field of a module, the zones it hands out
        names from when it is an export module, and its registry: what a rule row reads of the
        module. The evaluator gives each value and its source (D168); providers are read now."""
        if self.evaluator is None:
            return super().explain(module)
        provided = provided_values(self.config, self.providers, self.graph.modules.get(module))
        with engine_errors():
            rows, handout, registry = self.evaluator.explain_labels(module, json.dumps(provided))
        out = [(name, render(self.value_of(kind, items)), source_text(why, source)) for name, (kind, items), why, source in rows]
        if handout is not None:
            out.append((HANDOUT_ZONES, render(self.value_of(*handout)), "hand-outs"))
        if registry is not None:
            name, lifecycle = registry
            out.append(("registry", name, "registries"))
            out.append(("lifecycle", render(self.value_of(*lifecycle)), f"registries.{name}.lifecycle"))
        return out

    def kind_members(self, spec: KindSpec) -> frozenset[str]:
        """The evaluator's members of a kind: the Python labeler would classify every symbol."""
        if self.evaluator is None:
            return super().kind_members(spec)
        with engine_errors():
            return frozenset(self.evaluator.kind_members(spec.name))

    def level_groups(self, spec: LevelSpec) -> list[str] | None:
        """The evaluator's groups of a level, each named by its value's text (`label_text`)."""
        if self.evaluator is None:
            return None
        with engine_errors():
            found = self.evaluator.level_groups(list(self.config.levels).index(spec.name))
        return sorted({label_text(self.value_of(kind, items).data) for kind, items in found})
