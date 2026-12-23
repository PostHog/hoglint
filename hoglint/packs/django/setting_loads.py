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
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from hoglint.core.memo import ItemOutput, Items, Made, PerFileRead, TracedQuery, decode_outputs, encode_outputs
from hoglint.core.postings import party
from hoglint.core.reader import CallSites

if TYPE_CHECKING:
    from hoglint.packs.django.pack import DjangoRun
from hoglint.core.records import str_literal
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
            for name, (count, found) in SettingValues.module_inputs(reader.tables.record(module) or {}).items():
                bindings[name] += count
                if found:
                    literals[name] = found[-1]
        names = bindings.keys() | literals.keys()
        return {name: literals.get(name) if bindings[name] == 1 else None for name in names}

    @staticmethod
    def module_inputs(record: Mapping[str, Any]) -> dict[str, tuple[int, list[str]]]:
        """What `read` takes of one module, by name: the count of its bindings there, and the
        string literals of its plain or annotated assignments at module level, in source order.
        The symbol digest reads a settings module through here too, so the two cannot differ."""
        bindings: Counter[str] = Counter()
        literals: dict[str, list[str]] = {}
        for _, _, name, count, _, _ in record.get("binds", ()):
            bindings[name] += count
        for row in record.get("assigns", ()):
            if row["s"] != -1 or row.get("op") not in ("=", ":"):
                continue
            literal = str_literal(row.get("v"))
            if literal is None:
                continue
            for target in row["t"]:
                if isinstance(target, str) and "." not in target:
                    literals.setdefault(target, []).append(literal)
        return {name: (bindings[name], literals.get(name, [])) for name in bindings.keys() | literals.keys()}

    def value(self, name: str) -> str | None:
        return self.values.get(name, self.defaults.get(name))


class SettingLoads:
    """The `dotted-path` edge of each loader call whose first argument is `settings.X`."""

    def __init__(self, reader: PackReader, settings_modules: Sequence[str]) -> None:
        self.reader = reader
        self.modules = settings_modules
        self.setting = TracedQuery(reader.tracer, "django.loader-setting", self.value, plain=True)
        self.setting.answer_reads()
        self.literals: dict[str, str | None] | None = None

    def value(self, name: str) -> str | None:
        if self.literals is None:
            settings = SettingValues(self.reader, self.modules)
            self.literals = {**settings.defaults, **settings.values}
        return self.literals.get(name)

    def files(self) -> list[FileScope]:
        return party(self.reader)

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
        at_scope, _, line, column, flags, _, args, *_ = row
        value = self.setting(setting)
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
            out.extend(self.for_file(scope, rows))
        return out

    def settings_loaded(self) -> set[str]:
        """The names of the settings the loader calls read: what the edges of `produce` rest on in
        the settings modules (hoglint/packs/django/symbol_inputs.py)."""
        out: set[str] = set()
        for scope, rows in self.reader.calls_named(self.files(), "calls", self.callee_names()):
            out.update(setting for _, setting, _ in self.loads(scope, rows))
        return out

    def for_file(self, scope: FileScope, rows: list[list]) -> list[Edge]:
        return [self.edge(scope, row, setting, loader) for row, setting, loader in self.loads(scope, rows)]

    def loads(self, scope: FileScope, rows: list[list]) -> list[tuple[list, str, str]]:
        """Each row of `rows` that loads a setting by name, with the setting and the loader."""
        out: list[tuple[list, str, str]] = []
        for row in rows:
            at_scope, _, line, _, _, callee, args, *_ = row
            if not args:
                continue
            setting = self.setting_of(scope, args[0], at_scope, line)
            if setting is None:
                continue
            loader = self.name_of(scope, callee, at_scope, line)
            if loader in LOADERS:
                out.append((row, setting, loader))
        return out


class SettingItems(Items):
    """Fold defaults before calls. Candidate membership follows aliases,
    including an alias added in another file. Keep step-level addresses."""

    def __init__(self, run: DjangoRun) -> None:
        self.run = run
        assert run.apps is not None
        self.loader = SettingLoads(run.reader, run.apps.settings_modules)
        files = self.loader.files()
        self.sites = CallSites(run.reader, files, self.loader.callee_names())
        self.files = {s.path: s for s in self.sites.files}
        self.calls = PerFileRead(run.reader.tracer, "django.loader-calls", self.sites.positions, list, [])
        self.edges: list[Made] = []

    def folds(self) -> list[str]:
        return ["values"]

    def keys(self) -> list[str]:
        return list(self.files)

    def run_item(self, key: str) -> ItemOutput:
        if key == "values":
            assert self.run.apps is not None
            settings = SettingValues(self.run.reader, self.run.apps.settings_modules)
            return ItemOutput([], {**settings.defaults, **settings.values})
        scope = self.files[key]
        self.run.reader.note_file(scope)
        self.calls.read(key)
        return ItemOutput([], encode_outputs([*self.loader.for_file(scope, self.sites.at(scope))]))

    def take(self, key: str, data: Any) -> None:
        if key == "values":
            self.loader.literals = data
        else:
            self.edges.extend(decode_outputs(data))

    def finish(self) -> list[Made]:
        return self.edges
