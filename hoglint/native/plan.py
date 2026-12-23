"""The plan the native evaluator runs (src/link/rules/plan.rs): the config of one run as data.

Python loads and validates the config; the plan hands Rust its fields and domains, assignments,
zones, registries, exports with their audiences, kinds, and each rule as its class plans itself.
Nothing in it is computed per module or per symbol, except what a Python provider gives each
module, and only when the evaluator says something the plan holds reads a provider-set field
(D54). Rust settles those values with the assignments and zones (D168).
"""

from __future__ import annotations

import json
import hashlib
from collections.abc import Callable
from typing import Any

from hoglint.config.model import Config, FieldSpec
from hoglint.labels import Candidate, ProviderRunner, label_text
from hoglint.native.graph import NativeGraph
from hoglint.rules.base import RuleType
from hoglint.rules.exports import core_shape_bases
from hoglint.rules.plan import selector_tree
from hoglint.selectors import FieldType


def set_value(spec: FieldSpec | None, value: Any) -> dict[str, Any]:
    """A value an assignment sets: a set field's items (strings, as the schema checks), a string
    (maybe a template), a bool, or the `str()` and `repr()` of anything else."""
    if spec is not None and spec.type is FieldType.SET and isinstance(value, list):
        return {"items": list(value)}
    if isinstance(value, bool):
        return {"bool": value}
    if isinstance(value, str):
        return {"text": value}
    return {"other": [str(value), repr(value)]}


def provider_value(spec: FieldSpec, candidate: Candidate | None) -> dict[str, Any] | None:
    """What a provider gives one path for one field, as the plan sends it: the value as an
    assignment's (a collection is a set field's items, else its `label_text`), the `repr` a
    conflict names it by, and the provider's source."""
    if candidate is None:
        return None
    value = candidate.value
    if isinstance(value, (frozenset, set, list, tuple)) and spec.type is FieldType.SET:
        sent: dict[str, Any] = {"items": sorted(str(item) for item in value)}
    elif isinstance(value, bool):
        sent = {"bool": value}
    elif isinstance(value, str):
        sent = {"text": value}
    else:
        sent = {"other": [label_text(value), repr(value)]}
    return {"value": sent, "repr": repr(value), "source": candidate.source}


def provider_fields(config: Config) -> frozenset[str]:
    """The fields a provider sets."""
    return frozenset(name for spec in config.providers.values() for name in spec.sets)


def fields_plan(config: Config) -> list[dict[str, Any]]:
    provided = provider_fields(config)
    return [
        {
            "name": spec.name,
            "type": spec.type.value,
            "on_symbol": spec.on == "symbol",
            "provided": spec.name in provided,
            "domain": None
            if spec.domain is None
            else {
                "everywhere": spec.domain.everywhere,
                "globs": list(spec.domain.globs),
                "selector": selector_tree(spec.domain.selector),
            },
        }
        for spec in config.fields.values()
    ]


def assigns_plan(config: Config) -> list[dict[str, Any]]:
    fields = config.fields
    return [
        {
            "match": list(assign.match),
            "except_paths": list(assign.except_paths),
            "except_values": [[name, list(values)] for name, values in assign.except_values],
            "only_values": [[name, list(values)] for name, values in assign.only_values],
            "sets": [[name, set_value(fields.get(name), value)] for name, value in assign.sets],
            "override": assign.override,
            "symbols": None
            if assign.symbols is None
            else {
                "decorated_by": list(assign.symbols.decorated_by),
                "subclass_of": list(assign.symbols.subclass_of),
                "names": list(assign.symbols.names),
            },
            "source": assign.label(),
        }
        for assign in config.assigns
    ]


def zones_plan(config: Config) -> dict[str, Any]:
    zones = config.zones
    return {
        "within": list(zones.within),
        "default": zones.default,
        "default_sources": [f"default private zone under {within}" for within in zones.within],
        "zones": [
            {
                "name": zone.name,
                "parent": zone.parent,
                "paths": list(zone.paths),
                "override": zone.override,
                "source": f"zones.{zone.name} ({zone.source})",
            }
            for zone in zones.zones
        ],
    }


def kinds_plan(config: Config) -> list[dict[str, Any]]:
    """`[kinds]` as the plan sends them (`KindPlan`), in config order."""
    return [
        {
            "name": spec.name,
            "subclass_of": list(spec.subclass_of),
            "decorated_by": list(spec.decorated_by),
            "abstract_": spec.abstract,
            "decl": spec.decl,
        }
        for spec in config.kinds.values()
    ]


def label_plan(config: Config) -> str:
    """What the labels of paths read with no link (`PathLabels`), as JSON."""
    return json.dumps({"fields": fields_plan(config), "assigns": assigns_plan(config), "zones": zones_plan(config)})


def provided_values(config: Config, providers: ProviderRunner, path: str | None) -> list[dict[str, Any] | None]:
    """Per field, what a provider gives `path` (None for a field no provider sets, and for no
    path)."""
    given = providers.values(path) if path is not None else {}
    return [provider_value(spec, given.get(name)) for name, spec in config.fields.items()]


class RulePlan:
    """The plan of one run over a native graph, and each rule's place in it."""

    def __init__(
        self,
        config: Config,
        graph: NativeGraph,
        providers: ProviderRunner,
        rules: list[RuleType],
        focus: list[str] | None = None,
    ) -> None:
        self.config = config
        self.graph = graph
        self.providers = providers
        self.rules = rules
        self.specs = [rule.spec for rule in rules]
        self.index = {spec.id: at for at, spec in enumerate(self.specs)}
        self.shape_at = {name: at for at, name in enumerate(config.shapes)}
        # The modules a scoped evaluator labels, in graph order (`Rules.focus_modules`): the quick
        # check judges only the commit's modules, so labelling the rest would cost a whole-graph
        # pass. None labels every graph module, as the full check does.
        self.focus = focus

    def modules(self) -> list[str]:
        """The graph's modules in the order of every per-module column of the plan."""
        if self.focus is not None:
            return list(self.focus)
        return list(self.graph.modules)

    def provided(self, names: list[str]) -> list[dict[str, Any]]:
        """What each provider gives every module, per provider-set field, when the plan reads any
        provider-set field (`names`); else nothing. Every such field is sent: a module whose
        provider values disagree with another source on any of them reads as a conflict where a
        rule reads one."""
        if not names:
            return []
        fields = self.config.fields
        provided = sorted(provider_fields(self.config), key=list(fields).index)
        columns: dict[str, list[Any]] = {name: [] for name in provided}
        modules = self.graph.modules
        paths = modules.values() if self.focus is None else [modules[module] for module in self.focus]
        for path in paths:
            given = self.providers.values(path)
            for name in provided:
                columns[name].append(provider_value(fields[name], given.get(name)))
        return [{"field": name, "values": columns[name]} for name in provided]

    def data(self) -> dict[str, Any]:
        """The plan with no provider column: `text` adds the ones the evaluator reads."""
        config = self.config
        modules = self.modules()
        return {
            "module_count": len(modules),
            "group": config.roles.group or None,
            "modules": hashlib.sha256("\n".join(modules).encode()).hexdigest(),
            "fields": fields_plan(config),
            "assigns": assigns_plan(config),
            "zones": zones_plan(config),
            "registries": [
                {
                    "name": spec.name,
                    "module": spec.module,
                    "loader": spec.loader,
                    "attribute": spec.attribute,
                    "lifecycle": spec.lifecycle,
                }
                for spec in config.registries.values()
            ],
            "exports": [
                {
                    "name": spec.name,
                    "within": spec.within,
                    "paths": list(spec.paths),
                    "subclass_of": list(spec.subclass_of),
                    "symbols": list(spec.symbols),
                    "audience": selector_tree(spec.audience),
                    "shape": self.shape_at[spec.shape],
                }
                for spec in config.exports.values()
            ],
            "shapes": [
                {
                    "name": policy.name,
                    "data": list(policy.data),
                    "allow": list(policy.allow),
                    "deny": list(policy.deny),
                    "behavior": policy.behavior or None,
                    "incomplete": policy.unknown == "incomplete",
                    "signatures": policy.signatures,
                    "allow_symbols": selector_tree(policy.allow_symbols),
                    "owned_elsewhere": selector_tree(policy.owned_elsewhere),
                    "unknown_types": list(policy.unknown_types),
                }
                for policy in config.shapes.values()
            ],
            "core_bases": core_shape_bases(),
            "kinds": kinds_plan(config),
            "provided": [],
            "failed": sorted(self.providers.failed_fields),
            "rules": [rule.plan() for rule in self.rules],
            "levels": [
                {"group_by": level.group_by, "select": selector_tree(level.select)} for level in config.levels.values()
            ],
            "repeats": sorted(self.graph.repeats.items()),
        }

    def text(self, reads: Callable[[str], list[str]]) -> str:
        """The plan as JSON, with the column of every provider-set field the evaluator says its
        compiled plan reads (`reads`, D54)."""
        data = self.data()
        data["provided"] = self.provided(reads(json.dumps(data)))
        return json.dumps(data)
