"""What the pack's symbol facts read, file by file, so a quick check can tell whether a commit may
move one without running the pack (the symbol hooks of `hoglint.plugins.Pack`).

The model and app facts (`ModelFacts`) rest on: which classes are models or app configs, from
every class base of the tree resolved through imports, re-exports, star imports and lazy maps; each
model's own `Meta` and the first one its MRO passes on; the `name`, `label` and `default` of the
classes in an app config's MRO; and the settings events that build `INSTALLED_APPS`. Each of these
reads sits in one file, and a file's digest covers the reads that sit in it, so equal digests for
a commit's files mean equal facts. This module reads them with the code that reads them for the
facts (`ClassBody`, `meta_parent_values`, `AppReader.class_attrs`, `SettingsReader.events`); a
reader there that starts to read a new input needs it here too.

The settings part also covers the settings that loader calls read by name (`SettingLoads`): the
`dotted-path` edge of such a call sits in the caller's file but rests on the setting's bindings
and literal in the settings modules (`SettingValues.module_inputs`), and on what that literal
resolves to, which the reads trace as they trace an `INSTALLED_APPS` entry. A commit that changes
only a settings module or the module the value names would move the edge unseen otherwise. A
commit with a new loader call in a file it stages or a stale file it reads goes to a first run,
which stores the names again (hoglint/focused/loader_calls.py). A written limit: a loader call that
arrives without a check, by a pull or a merge, in a file no later commit reads. Until the next
first run its setting is not among the stored names, as the file's own rows are not among the
index's.

It also covers the settings that name a model for another pack edge: the target of a relation
(`AUTH_USER_MODEL`, or any setting under a proxy's prefix) and the app a migration depends on. The
pack answers those from its replay of the settings modules (`AppRegistry.setting`), so the part
holds the string the replay of each module leaves them. A written limit: a migration added after
the first run that names a setting no other one names, outside every prefix.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from hoglint.core.records import NO_CONST, value_text
from hoglint.core.symbols import ModuleTable, entity
from hoglint.ledger.cache import digest_of
from hoglint.model import EntityId
from hoglint.packs.django.apps import APP_CONFIG, INSTALLED_APPS, AppReader, SettingsReader, SettingsValues
from hoglint.packs.django.config import DjangoPackConfig
from hoglint.packs.django.migrations import settings_named
from hoglint.packs.django.models import AUTH_USER_MODEL, MODEL_BASE, ClassBody, meta_parent_values
from hoglint.packs.django.setting_loads import SettingLoads, SettingValues
from hoglint.plugins import SymbolView

# A class whose MRO holds one of these may hold a fact.
ROOTS = (MODEL_BASE, APP_CONFIG)
# The `Meta` keys the facts read: presence through `app_label` and `abstract`, and `proxy`.
META_KEYS = ("abstract", "app_label", "proxy")
# The class attributes an app config's name and label are read from, along its MRO.
CONFIG_KEYS = ("default", "label", "name")
# Tokens of a read that is not one name of a module's bindings: its star imports, its lazy map,
# and whether it exists and is a package.
STARS = "<stars>"
LAZY = "<lazy>"
MODULE = "<module>"
# The trace's read kinds that look up one name of a module.
NAME_READS = frozenset({"found", "missing", "def", "class"})
MODULE_READS = frozenset({"module", "head"})
# The order the quick check names a moved part in: a file added or deleted moves all of them.
PARTS = ("module", "classes", "bindings", "settings")
# The pseudo-path that holds the reads of the `INSTALLED_APPS` entries and of the loaded settings'
# values: no file owns them, so no quick patch replaces them. A commit that moves what one of them
# resolves to changes a digest first.
ENTRIES = ""
# The fact keys of `ModelFacts` the digest covers. Not `databases`: an app's database aliases come
# from the migration graph, whose files no part reads, so a quick check sends every commit to a
# first run when a served rule reads it (hoglint/focused/symbols.py, `PackSymbols.uncovered`).
SYMBOL_FIELDS = frozenset(
    {"kind", "app_label", "label", "abstract", "proxy", "concrete", "path", "entry", "known", "config"}
)


def plain(value: object) -> object:
    """A constant as JSON reads it: one no plain constant gave (`NO_CONST`) is a marker."""
    return "<not a constant>" if value is NO_CONST else value


def digest(value: object) -> str:
    return digest_of(value)[:32]


def binding_form(binding: tuple | None) -> object:
    """A binding without its position: a class or def by its kind and stub marker, else as is."""
    if binding is None:
        return None
    if binding[0] in ("class", "def"):
        return [binding[0], binding[2]]
    return list(binding)


def bare_names(value: object) -> set[str]:
    """Every string without a dot in a value tree: the names a settings value may look up, and
    some literals besides, which only widen the closure."""
    if isinstance(value, str):
        return {value} if "." not in value else set()
    if isinstance(value, dict):
        return {name for item in value.values() for name in bare_names(item)}
    if isinstance(value, list | tuple):
        return {name for item in value for name in bare_names(item)}
    return set()


@dataclass(frozen=True)
class DigestContext:
    """What the first run stored for the digests (`DjangoSymbolInputs.context`): the relevant
    classes, the classes in an app config's MRO, the closure of `INSTALLED_APPS`, the settings
    that loader calls read, and the settings that name a model."""

    relevant: frozenset[str]
    configs: frozenset[str]
    closure: frozenset[str]
    loaded: frozenset[str]
    named: frozenset[str]

    @staticmethod
    def of(stored: Mapping[str, list[str]]) -> DigestContext:
        return DigestContext(
            relevant=frozenset(stored["relevant"]),
            configs=frozenset(stored["configs"]),
            closure=frozenset(stored["closure"]),
            loaded=frozenset(stored["loaded"]),
            named=frozenset(stored["named"]),
        )


class DjangoSymbolInputs:
    """The pack's three symbol hooks over one link (`view`)."""

    def __init__(self, config: DjangoPackConfig, view: SymbolView) -> None:
        self.config = config
        self.view = view
        self.reader = view.reader
        # A proxy or a helper reads the setting its prefix and a name in the code make.
        self.prefixes = tuple(proxy.prefix for proxy in (*config.settings_proxies, *config.setting_name_helpers))

    # ── context ──

    def context(self) -> dict[str, list[str]]:
        """The relevant classes: models and app configs, every class in their MROs, and the
        classes their `Meta` bases name; the classes in an app config's MRO; the closure of
        `INSTALLED_APPS` in the settings; the settings that loader calls read by name; and the
        ones that name a model, but for those under a prefix (`names_a_model`)."""
        # A subclass search may walk the whole tree, so the app configs are found once for both.
        configs = self.reader.subclasses(APP_CONFIG)
        return {
            "relevant": sorted(self.relevant([*self.reader.subclasses(MODEL_BASE), *configs])),
            "configs": sorted(self.configs(configs)),
            "closure": sorted(self.closure()),
            "loaded": sorted(self.loaded()),
            "named": sorted({AUTH_USER_MODEL, *settings_named(self.reader, self.config)}),
        }

    def relevant(self, roots: list[EntityId]) -> set[str]:
        """`roots` (the models and the app configs), every class in their MROs, and every class a
        `Meta` base of one of them names."""
        queue = list(roots)
        seen: set[str] = set()
        while queue:
            ref = queue.pop()
            if str(ref) in seen:
                continue
            seen.add(str(ref))
            queue.extend(self.reader.classes.mro(ref)[1:])
            queue.extend(self.meta_parents(ref))
        return seen

    def configs(self, configs: list[EntityId]) -> set[str]:
        """Every class in the MRO of an app config of `configs`, where `AppReader.config_attrs`
        reads the `name`, `label` and `default` of an app."""
        return {str(cls) for ref in configs for cls in self.reader.classes.mro(ref)}

    def meta_parents(self, ref: EntityId) -> list[EntityId]:
        found = self.reader.classes.located(ref)
        if found is None:
            return []
        record, idx = found
        meta = ClassBody(self.reader.bodies(record), idx).meta_idx
        if meta is None:
            return []
        parents = [self.reader.resolver.resolve_class(ref.module, value) for value in meta_parent_values(record, meta)]
        return [parent for parent in parents if parent is not None]

    def settings_modules(self) -> list[str]:
        return SettingsReader(self.reader).modules(self.config.settings_modules)

    def is_settings(self, module: str) -> bool:
        return any(fnmatch.fnmatchcase(module, pattern) for pattern in self.config.settings_modules)

    def settings_events(self, module: str) -> list[tuple[str, str, object]]:
        return SettingsReader.events(self.reader.tables.record(module) or {})

    def loaded(self) -> set[str]:
        return SettingLoads(self.reader, self.settings_modules()).settings_loaded()

    def closure(self) -> set[str]:
        """`INSTALLED_APPS` and every name an event on a closure name may look up, found or not."""
        events = [event for module in self.settings_modules() for event in self.settings_events(module)]
        closure = {INSTALLED_APPS}
        grown = True
        while grown:
            grown = False
            for _, name, value in events:
                if name not in closure:
                    continue
                for found in bare_names(value) - closure:
                    closure.add(found)
                    grown = True
        return closure

    # ── reads ──

    def reads(self, paths: Collection[str] | None) -> dict[str, list[list[str]]]:
        """Per file of `paths` (every repository file when None), what resolving the bases of
        the classes it defines reads in other modules, as (module, token); with None, also the
        reads of the `INSTALLED_APPS` entries and the loaded settings' values under `ENTRIES`. A
        module's stub counts as its file: its reads sit under the module's own file, which a
        changed stub reads again."""
        index = self.reader.index
        files = sorted(
            (path, module)
            for module, path in index.repo_modules.items()
            if paths is None or path in paths or index.stub_of.get(module) in paths
        )
        traces = self.view.trace([("class-bases", module, None) for _, module in files])
        out: dict[str, list[list[str]]] = {}
        for (path, module), trace in zip(files, traces, strict=True):
            found = self.tokens(trace, module)
            if found:
                out[path] = found
        if paths is None:
            entries = self.entry_reads()
            if entries:
                out[ENTRIES] = entries
        return out

    def tokens(self, trace: list[tuple[str, str, str]], own: str) -> list[list[str]]:
        """The reads of a trace outside module `own`, as (module, token): a name, `STARS`, `LAZY`
        or `MODULE`. Reads of a module the link finds outside the repository are left out, as no
        commit changes its file; a module it finds nowhere is kept, so a commit that adds it moves
        a digest."""
        index = self.reader.index
        repo = index.repo_modules
        found: set[tuple[str, str]] = set()
        for kind, module, name in trace:
            if module == own or (module not in repo and index.is_file_module(module)):
                continue
            if kind in NAME_READS:
                found.add((module, name))
            elif kind == "stars":
                found.add((module, STARS))
            elif kind == "lazy":
                found.add((module, LAZY))
            elif kind in MODULE_READS:
                found.add((module, MODULE))
        return [list(pair) for pair in sorted(found)]

    def entry_reads(self) -> list[list[str]]:
        """What resolving each `INSTALLED_APPS` entry and each loaded setting's value reads, and
        whether the `.apps` module of a module entry exists, where `default_config` looks for its
        config. A loader call's edge goes to what its setting's value resolves to."""
        modules = self.settings_modules()
        entries = SettingsReader(self.reader).read(modules).lists.get(INSTALLED_APPS, [])
        loads = SettingLoads(self.reader, modules)
        values = [loads.value(name) for name in sorted(loads.settings_loaded())]
        paths = [*entries, *(value for value in values if value is not None)]
        traces = self.view.trace([("resolve-dotted", path, None) for path in paths])
        found = {tuple(pair) for trace in traces for pair in self.tokens(trace, "")}
        found |= {(f"{entry}.apps", MODULE) for entry in entries}
        return [list(pair) for pair in sorted(found)]

    # ── digests ──

    def inputs(
        self, context: Mapping[str, list[str]], wanted: Mapping[str, list[str]], paths: Collection[str] | None
    ) -> dict[str, dict[str, str]]:
        """Per file of `paths` (when None, every file of a module the facts read in), a digest of
        each part of what the facts read there."""
        stored = DigestContext.of(context)
        by_module: dict[str, set[str]] = {}
        for name in stored.relevant:
            module, _, symbol = name.rpartition(".")
            by_module.setdefault(module, set()).add(symbol)
        index = self.reader.index
        if paths is None:
            modules = set(wanted) | set(by_module) | set(self.settings_modules())
            targets = []
            for module in sorted(modules):
                found = [index.repo_modules.get(module), index.stub_of.get(module)]
                targets.extend((path, module) for path in found if path is not None)
        else:
            targets = [(path, index.module_of.get(path)) for path in sorted(paths)]
        out: dict[str, dict[str, str]] = {}
        for path, module in targets:
            if module is None:
                continue
            parts = self.parts(module, stored, by_module.get(module, set()), wanted.get(module, []))
            if parts:
                out[path] = parts
        return out

    def parts(self, module: str, context: DigestContext, own: set[str], tokens: list[str]) -> dict[str, str]:
        """The digests of one module's parts: its relevant classes, the bindings other modules
        read of it (and the names of its relevant classes), what it holds of the settings the pack
        reads, and whether it exists, when any other part does or a read asks."""
        table = self.reader.tables.get(module)
        if table is None:
            return {}
        out: dict[str, str] = {}
        classes = self.classes_part(module, table, context)
        if classes:
            out["classes"] = digest(classes)
        bindings = self.bindings_part(table, set(tokens) - {MODULE}, own)
        if bindings:
            out["bindings"] = digest(bindings)
        if self.is_settings(module):
            settings = self.settings_part(module, context)
            if settings:
                out["settings"] = digest(settings)
        if out or MODULE in tokens:
            out["module"] = digest([self.reader.index.exists(module), self.reader.index.is_package(module)])
        return out

    def names_a_model(self, setting: str, context: DigestContext) -> bool:
        """Whether the pack may read `setting` by name for the model or the app its value names."""
        return setting in context.named or setting.startswith(self.prefixes)

    def settings_part(self, module: str, context: DigestContext) -> list[Any]:
        """A settings module's events on closure names, its bindings and literals of each loaded
        setting, and the string its replay leaves each setting that names a model; empty when it
        holds none of them."""
        record = self.reader.tables.record(module) or {}
        events = [list(event) for event in SettingsReader.events(record) if event[1] in context.closure]
        inputs = SettingValues.module_inputs(record)
        values = [
            [name, count, literals] for name, (count, literals) in sorted(inputs.items()) if name in context.loaded
        ]
        replayed = SettingsValues()
        SettingsReader.read_record(record, replayed)
        models = [[name, text] for name, text in sorted(replayed.strings.items()) if self.names_a_model(name, context)]
        if not events and not values and not models:
            return []
        return [events, values, models]

    def classes_part(self, module: str, table: ModuleTable, context: DigestContext) -> list[Any]:
        """Each class the module table binds to a class of the module's own source, in definition
        order, that is relevant or whose MRO holds a root: a name bound again later is no longer
        one of them, and a class that became a model is one."""
        out: list[Any] = []
        for name, _ in sorted(table.classes().items(), key=lambda item: item[1]):
            ref = entity(module, name)
            if str(ref) in context.relevant or self.under(ref, ROOTS):
                config = str(ref) in context.configs or self.under(ref, (APP_CONFIG,))
                out.append(self.class_row(ref, config))
        return out

    def under(self, ref: EntityId, roots: tuple[str, ...]) -> bool:
        return any(str(base) in roots for base in self.reader.classes.mro(ref)[1:])

    def class_row(self, ref: EntityId, config: bool) -> list[Any]:
        """A class as the facts read it: its name, its bases resolved, its own `Meta` (its parents
        resolved and its constants) and, for a class in an app config's MRO (`config`), the
        attributes an app config reads, without positions. A class joins such an MRO only when a
        base or a binding a base resolves through moves, which the digests cover already."""
        found = self.reader.classes.located(ref)
        if found is None:
            return [ref.symbol, None]
        record, idx = found
        bodies = self.reader.bodies(record)
        bases = [self.resolved(ref.module, base) for base in record["defs"][idx].get("bases", ())]
        meta: list[Any] | None = None
        meta_idx = ClassBody(bodies, idx).meta_idx
        if meta_idx is not None:
            parents = [self.resolved(ref.module, value) for value in meta_parent_values(record, meta_idx)]
            constants = bodies.constants(meta_idx)
            meta = [parents, {key: plain(constants[key]) for key in META_KEYS if key in constants}]
        if not config:
            return [ref.symbol, bases, meta]
        attrs = AppReader.class_attrs(bodies, idx)
        return [ref.symbol, bases, meta, {key: plain(attrs[key]) for key in CONFIG_KEYS if key in attrs}]

    def resolved(self, module: str, value: object) -> str:
        found = self.reader.resolver.resolve_class(module, value)
        return str(found) if found is not None else "?" + value_text(value)

    @staticmethod
    def bindings_part(table: ModuleTable, tokens: set[str], own: set[str]) -> list[Any]:
        """The bindings of the names read in the module and of its own relevant classes, its star
        imports, and the rows of its lazy map that a lookup of a read name may take: a lookup
        reads the row of its own name only, so another row moves no fact."""
        names = sorted(tokens - {STARS, LAZY})
        out: list[Any] = []
        for token in sorted(tokens | own):
            if token == STARS:
                out.append([token, list(table.star_imports)])
            elif token == LAZY:
                out.append([token, [[name, table.lazy.get(name)] for name in names]])
            else:
                out.append([token, binding_form(table.names.get(token))])
        return out
