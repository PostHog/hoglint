"""Loaders fed a setting by name: `import_string(settings.X)` and `import_module(settings.X)`.

Such a call loads what the setting's value names, so the calling module depends on it, not only
the settings module that spells the path. When `X` has exactly one binding in the settings
modules, at module level, and it is a plain or annotated assignment of one string literal, the
call is a `dotted-path` edge from the caller to what that literal names, with the setting's name
in its `setting` attr. A loader imported under another name (`import_string as load`) is the
loader. Any other setting cannot be told: one bound twice or more, by any form (two settings
modules, a branch, an unpacking, a `for` or `with` target, an import, a `def`, `del`, a store
under `global` in a function), bound to anything but one literal (a list, an `os.environ` read,
a call), changed by `+=`, or bound by no settings module and not by Django's own defaults
(`django.conf.global_settings`, when the run reads Django's sources). Its call is an unresolved
`dotted-path` edge, so a rule that reads paths cannot pass the call by.

A written limit: a value set at run time (`override_settings`, a test's `settings` fixture, an
environment-specific settings module the config does not name) is not followed. So is a setting
read any other way than `settings.X` as the loader's first argument (`settings.X[0]`,
`getattr(settings, name)`, a local the setting was assigned to), and a name a star import brings
in, which counts as no binding of the importing module.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence

from hoglint.core.sites import FileScope
from hoglint.model import Edge, Resolution
from hoglint.plugins import PackReader

SETTING_LOADS_PRODUCER = "django.setting-loads@1"
DOTTED_PATH = "dotted-path"
SETTINGS_OBJECT = "django.conf.settings"
GLOBAL_SETTINGS = "django.conf.global_settings"
LOADERS = frozenset({"django.utils.module_loading.import_string", "importlib.import_module"})
LOADER_NAMES = frozenset(loader.rpartition(".")[2] for loader in LOADERS)
MODULE = "module"


class SettingValues:
    """The one string literal each setting holds; None for a setting that holds anything else or
    has any binding besides that literal. A setting no settings module binds takes Django's
    default, when the run reads it."""

    def __init__(self, reader: PackReader, settings_modules: Sequence[str]) -> None:
        self.values = self.read(reader, settings_modules)
        self.defaults = self.read(reader, (GLOBAL_SETTINGS,))

    @staticmethod
    def read(reader: PackReader, modules: Sequence[str]) -> dict[str, str | None]:
        """Every name the modules bind at module level, with its literal when it is known: when
        the name has exactly one binding in all the modules, by any form (the extractor's `binds`
        rows count them all: an unpacking, `for`, `with`, `except`, a walrus, an import, `def`,
        `class`, `del`, a capture, a store under `global` in a function), and that binding is a
        plain or annotated assignment of one string literal."""
        bindings: Counter[str] = Counter()
        literals: dict[str, str] = {}
        for module in modules:
            record = reader.tables.record(module) or {}
            for _, _, name, count, _, _ in record.get("binds", ()):
                bindings[name] += count
            for row in record.get("assigns", ()):
                value = row.get("v")
                literal = row.get("op") in ("=", ":") and isinstance(value, dict) and set(value) == {"s"}
                if row["s"] != -1 or not literal:
                    continue
                for target in row["t"]:
                    if isinstance(target, str) and "." not in target:
                        literals[target] = value["s"]
        names = bindings.keys() | literals.keys()
        return {name: literals.get(name) if bindings[name] == 1 else None for name in names}

    def value(self, name: str) -> str | None:
        if name in self.values:
            return self.values[name]
        return self.defaults.get(name)


class SettingLoads:
    """The `dotted-path` edge of each loader call whose first argument is `settings.X`."""

    def __init__(self, reader: PackReader, settings_modules: Sequence[str]) -> None:
        self.reader = reader
        self.settings = SettingValues(reader, settings_modules)

    def files(self) -> list[FileScope]:
        return [
            scope
            for scope in self.reader.files
            if scope.record.get("status") == "ok" and self.reader.first_party.contains(scope.module)
        ]

    def name_of(self, scope: FileScope, text: str, at_scope: int, line: int) -> str:
        """The full name a dotted name in the code stands for: its origin, else its surface."""
        found = self.reader.context.value_lookup(scope, text, at_scope, line)
        if found is None:
            return ""
        if found.hit is not None:
            return str(found.hit.origin)
        return found.surface

    def setting_of(self, scope: FileScope, argument: object, at_scope: int, line: int) -> str | None:
        """`X` of a first argument written `settings.X`, with `settings` Django's settings."""
        if not isinstance(argument, str) or argument.startswith("?"):
            return None
        head, _, name = argument.rpartition(".")
        if not head or not name or self.name_of(scope, head, at_scope, line) != SETTINGS_OBJECT:
            return None
        return name

    def edge(self, scope: FileScope, row: list, setting: str, loader: str) -> Edge:
        at_scope, _, line, column, flags, _, args, _ = row
        value = self.settings.value(setting)
        targets: tuple = ()
        via: tuple = ()
        resolution = Resolution.UNRESOLVED
        if value is not None:
            hit, rest = self.reader.resolver.resolve_dotted(value)
            if hit is not None and not (rest and hit.kind == MODULE):
                targets, via = (hit.origin,), hit.via
                resolution = self.reader.first_party.resolution(hit.origin.module)
        return Edge(
            kind=DOTTED_PATH,
            site=scope.site(at_scope, line, column),
            surface=value if value is not None else args[0],
            targets=targets,
            resolution=resolution,
            contexts=scope.contexts(flags, at_scope),
            producer=SETTING_LOADS_PRODUCER,
            via=via,
            use="call",
            attrs=(("setting", setting), ("loader", loader)),
        )

    def callee_names(self) -> set[str]:
        """The last names a loader's call can be written with: its own, and each name an import
        binds it to (`from importlib import import_module as load`)."""
        names = set(LOADER_NAMES)
        for _, row in self.reader.importing(LOADER_NAMES):
            asname = row[7]
            if asname:
                names.add(asname)
        return names

    def produce(self) -> list[Edge]:
        """A candidate call is picked by its written name, and kept when the name resolves to a
        loader, so a function of a loader's name, or another function under a loader's alias,
        is left out."""
        out: list[Edge] = []
        for scope, rows in self.reader.calls_named(self.files(), "calls", self.callee_names()):
            for row in rows:
                at_scope, _, line, _, _, callee, args, _ = row
                if not args:
                    continue
                setting = self.setting_of(scope, args[0], at_scope, line)
                if setting is None:
                    continue
                loader = self.name_of(scope, callee, at_scope, line)
                if loader in LOADERS:
                    out.append(self.edge(scope, row, setting, loader))
        return out
