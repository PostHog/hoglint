"""INSTALLED_APPS, app labels and the module-to-app map, read statically from settings facts.

Never boots Django. An installed app without facts (a dev-only third-party app) keeps the label
Django would derive from its entry and reads as not `known`.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Mapping
from dataclasses import astuple, dataclass, field
from typing import Any

from hoglint.core.memo import TracedQuery, Tracer
from hoglint.core.reader import BuildReader
from hoglint.core.records import NO_CONST, RecordBodies, bound_names, const_of, sequence_items, str_literal
from hoglint.core.symbols import entity
from hoglint.model import EntityId
from hoglint.packs.django.config import DjangoPackConfig
from hoglint.plugins import PackReader

APP_CONFIG = "django.apps.config.AppConfig"
INSTALLED_APPS = "INSTALLED_APPS"


@dataclass(frozen=True)
class InstalledApp:
    """One INSTALLED_APPS entry. `name_read` is False when its AppConfig class sets `name` by a
    value hoglint cannot read: `name` then holds the entry, which need not be the app's package."""

    entry: str
    name: str
    label: str
    config: str | None
    known: bool
    name_read: bool


@dataclass(frozen=False)
class SettingsValues:
    """Module-level str constants and str lists of the settings modules, as one namespace."""

    strings: dict[str, str] = field(default_factory=dict)
    lists: dict[str, list[str]] = field(default_factory=dict)

    def literal(self, value: object) -> list[str] | None:
        """The str entries of a list/tuple literal, a `+` of them, or a known list name."""
        items = sequence_items(value) if isinstance(value, dict) and "set" not in value else None
        if items is not None:
            out: list[str] = []
            for elt in items:
                if isinstance(elt, dict) and "star" in elt:
                    out.extend(self.literal(elt["star"]) or [])
                    continue
                found = str_literal(elt)
                if found is not None:
                    out.append(found)
            return out
        if isinstance(value, dict) and value.get("bin") == "+":
            left, right = self.literal(value["l"]), self.literal(value["r"])
            if left is None or right is None:
                return None
            return left + right
        if isinstance(value, str) and "." not in value and value in self.lists:
            return list(self.lists[value])
        return None

    def assign(self, target: str, value: object) -> None:
        text = str_literal(value)
        if text is not None:
            self.strings[target] = text
            return
        found = self.literal(value)
        if found is not None:
            self.lists[target] = found

    def extend(self, target: str, value: object) -> None:
        found = self.literal(value)
        if found is not None:
            self.lists.setdefault(target, []).extend(found)

    def append(self, target: str, value: str) -> None:
        self.lists.setdefault(target, []).append(value)


class SettingsReader:
    """Replays assigns, `+=` and `X.append(<const>)` of each settings module in source order."""

    def __init__(self, reader: PackReader) -> None:
        self.reader = reader

    def modules(self, patterns: tuple[str, ...]) -> list[str]:
        out: list[str] = []
        for pattern in patterns:
            if "*" not in pattern:
                matches = [pattern]
            elif isinstance(self.reader, BuildReader):
                matches = self.reader.matching_modules(pattern)
            else:
                matches = sorted(m for m in self.reader.index.path_of if fnmatch.fnmatchcase(m, pattern))
            out.extend(m for m in matches if self.reader.index.is_file_module(m) and m not in out)
        return out

    def read(self, modules: list[str]) -> SettingsValues:
        values = SettingsValues()
        for module in modules:
            self.read_record(self.reader.tables.record(module) or {}, values)
        return values

    @staticmethod
    def events(record: Mapping[str, Any]) -> list[tuple[str, str, object]]:
        """What a replay of one settings module does, in source order: (kind, name, value) of
        each assign, `+=` and `X.append(<str>)` at module level, without positions."""
        events: list[tuple[int, int, str, str, object]] = []
        for row in record.get("assigns", ()):
            if row["s"] != -1 or "v" not in row:
                continue
            names = [t for t in row["t"] if isinstance(t, str) and "." not in t]
            if row["op"] in ("=", ":"):
                events.extend((row["l"], row["c"], "assign", name, row["v"]) for name in names)
            elif row["op"] == "+=":
                events.extend((row["l"], row["c"], "extend", name, row["v"]) for name in names)
        for _, _, line, column, _, callee, args, *_ in record.get("calls", ()):
            receiver, _, attr = callee.rpartition(".")
            if attr != "append" or not receiver or "." in receiver or receiver == "?" or len(args) != 1:
                continue
            found = str_literal(args[0])
            if found is not None:
                events.append((line, column, "append", receiver, found))
        return [(kind, name, value) for _, _, kind, name, value in sorted(events, key=lambda e: (e[0], e[1]))]

    @staticmethod
    def read_record(record: dict, values: SettingsValues) -> None:
        for kind, name, value in SettingsReader.events(record):
            if kind == "assign":
                values.assign(name, value)
            elif kind == "extend":
                values.extend(name, value)
            else:
                values.append(name, str(value))


class AppRegistry:
    """The installed apps and the settings they were read from. Each answer is a read of the
    registry, which the `django.apps` item builds: its data is `data()`, and `restore` makes the
    registry again from it."""

    APPS = "django.apps"
    SETTING = "django.setting"
    APP_LABEL = "django.app-label"

    def __init__(
        self, settings_modules: list[str], settings: SettingsValues, apps: list[InstalledApp], tracer: Tracer
    ) -> None:
        self.read_settings_modules = settings_modules
        self.settings = settings
        self.installed = apps
        self.by_name_length = sorted(apps, key=lambda a: -len(a.name))
        self.module_labels: dict[str, str | None] = {}
        self.listed = TracedQuery(tracer, self.APPS, self.listing, plain=True)
        self.settings_read = TracedQuery(tracer, self.SETTING, settings.strings.get, plain=True)
        self.labels = TracedQuery(tracer, self.APP_LABEL, self.label_of, plain=True)

    def data(self) -> list[Any]:
        return [
            self.read_settings_modules,
            self.settings.strings,
            self.settings.lists,
            [list(astuple(app)) for app in self.installed],
        ]

    @staticmethod
    def restore(data: list[Any], tracer: Tracer) -> AppRegistry:
        settings_modules, strings, lists, apps = data
        settings = SettingsValues(dict(strings), {name: list(values) for name, values in lists.items()})
        return AppRegistry(list(settings_modules), settings, [InstalledApp(*app) for app in apps], tracer)

    def answer_reads(self) -> None:
        """Answers the registry's reads again in this run (`Tracer.answer_with`)."""
        self.listed.tracer.publish((self.APPS, self.APP_LABEL, self.SETTING), self.data)
        for read in (self.listed, self.settings_read, self.labels):
            read.answer_reads()

    def listing(self, which: str) -> list[Any]:
        return self.installed if which == "apps" else self.read_settings_modules

    @property
    def apps(self) -> list[InstalledApp]:
        return self.listed("apps")

    @property
    def settings_modules(self) -> list[str]:
        return self.listed("settings_modules")

    def setting(self, name: str) -> str | None:
        return self.settings_read(name)

    def app_for_module(self, module: str) -> InstalledApp | None:
        for app in self.by_name_length:
            if module == app.name or module.startswith(app.name + "."):
                return app
        return None

    def label_of(self, module: str) -> str | None:
        if module not in self.module_labels:
            app = self.app_for_module(module)
            self.module_labels[module] = app.label if app is not None else None
        return self.module_labels[module]

    def label_for_module(self, module: str) -> str | None:
        return self.labels(module)


class AppReader:
    """Reads the installed apps of the settings modules: each entry's AppConfig, name and label."""

    def __init__(self, reader: PackReader) -> None:
        self.reader = reader

    def read(self, config: DjangoPackConfig) -> AppRegistry:
        settings_modules = SettingsReader(self.reader).modules(config.settings_modules)
        settings = SettingsReader(self.reader).read(settings_modules)
        apps = [self.app_for_entry(e) for e in settings.lists.get(INSTALLED_APPS, [])]
        return AppRegistry(settings_modules, settings, apps, self.reader.tracer)

    def config_attrs(self, ref: EntityId) -> dict[str, object]:
        """The class attributes along the MRO, a base's first. A name a class binds in any way but
        one plain constant assignment in its body holds NO_CONST, which hides what its bases gave
        it: the pack cannot read it."""
        attrs: dict[str, object] = {}
        for cls in reversed(self.reader.classes.mro(ref)):
            found = self.reader.classes.located(cls)
            if found is not None:
                attrs.update(self.class_attrs(self.reader.bodies(found[0]), found[1]))
        return attrs

    @staticmethod
    def class_attrs(bodies: RecordBodies, idx: int) -> dict[str, object]:
        """What one class binds: rows in its body at any depth (a second binding, `+=`, a binding
        under an `if` or `try`, an unpacking) and stores on the class in its module
        (`Config.name = ...`). Only a single plain `=` of a constant in the body itself reads."""
        rows: dict[str, list[dict]] = {}
        for row in bodies.every_assign(idx):
            if row["op"] == ":" and "v" not in row:
                continue
            for name in bound_names(row["t"]):
                rows.setdefault(name, []).append(row)
        definition = bodies.defs[idx]
        if definition["s"] == -1:
            prefix = f"{definition['n']}."
            for row in bodies.every_assign(-1):
                for target in row["t"]:
                    if isinstance(target, str) and target.startswith(prefix) and "." not in target[len(prefix) :]:
                        rows.setdefault(target[len(prefix) :], []).append(row)
        attrs: dict[str, object] = {}
        for name, found in rows.items():
            row = found[0]
            plain = row.get("f", 0) == bodies.body_flags(idx) and row["op"] in ("=", ":") and "v" in row
            attrs[name] = const_of(row["v"]) if len(found) == 1 and plain else NO_CONST
        return attrs

    def ancestry_known(self, ref: EntityId) -> bool:
        """Whether hoglint has every class of the MRO and resolves every base each one names."""
        for cls in self.reader.classes.mro(ref):
            node = self.reader.classes.node(cls)
            if node is None or len(node.get("bases", [])) != len(self.reader.classes.bases(cls)):
                return False
        return True

    def is_app_config(self, ref: EntityId) -> bool:
        return str(ref) != APP_CONFIG and self.reader.classes.is_subclass(ref, APP_CONFIG)

    def default_config(self, entry: str) -> EntityId | None:
        """Django's choice of AppConfig in `<entry>.apps`: the only one, else the only default=True."""
        table = self.reader.tables.get(f"{entry}.apps")
        if table is None:
            return None
        candidates = []
        for name in table.classes():
            ref = entity(table.name, name)
            if self.is_app_config(ref) and self.config_attrs(ref).get("default") is not False:
                candidates.append(ref)
        if len(candidates) == 1:
            return candidates[0]
        defaults = [c for c in candidates if self.config_attrs(c).get("default") is True]
        return defaults[0] if len(defaults) == 1 else None

    def app_for_entry(self, entry: str) -> InstalledApp:
        hit, rest = self.reader.resolver.resolve_dotted(entry)
        found = hit if hit is not None and not rest else None
        config: EntityId | None = None
        if found is not None and found.kind == "class" and self.is_app_config(found.origin):
            config = found.origin
        elif found is not None and found.kind == "module":
            config = self.default_config(entry)
        if config is None:
            # A class entry may be an AppConfig through a base hoglint cannot resolve: Django then
            # imports the app by the class's `name`, not by the entry.
            name_read = found is None or found.kind != "class" or self.ancestry_known(found.origin)
            return InstalledApp(entry, entry, entry.rpartition(".")[2], None, found is not None, name_read)
        attrs = self.config_attrs(config)
        # Django reads the app's package from the class's `name`, and refuses a class without one.
        found_name = attrs.get("name")
        name_read = isinstance(found_name, str) and found_name != ""
        name = found_name if name_read else entry
        found_label = attrs.get("label")
        label = found_label if isinstance(found_label, str) and found_label else name.rpartition(".")[2]
        return InstalledApp(entry, name, label, str(config), True, name_read)
