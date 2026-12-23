"""What packs read of a snapshot, backed by the native link.

Records, file scopes, tables and the module index are Python views over the link. Every
resolution goes to the link, so packs see the resolver caches the core producers left. A record
decodes one fact kind the first time a pack reads it, from that record's text alone.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from functools import cached_property
from typing import Any

import orjson

from hoglint.constants import context_sets
from hoglint.core.config import CoreConfig
from hoglint.core.memo import NULL_TRACER, FileKeysMap, Traced, TracedMap, TracedQuery, Tracer
from hoglint.core.modules import FirstParty
from hoglint.core.postings import Scopes
from hoglint.core.records import RecordBodies
from hoglint.core.sites import MODULE_SCOPE, FileScope, Lookup
from hoglint.core.symbols import Hit, ModuleTable, Tables, module_assigns
from hoglint.core.work import count, load_field
from hoglint.model import Context, EntityId, Site
from hoglint.native.graph import EdgeMaker

Hits = tuple[str, list[tuple[str, str]]]


ABSENT = object()
# Bits of a def's flags in `Link.def_scopes`.
IN_FUNCTION = 1
IS_CLASS = 2


class NativeRecord(dict[str, Any]):
    """One file's record. A key decodes from the extractor's JSON text on first read and is
    kept; a key the record lacks is kept as ABSENT, so each one crosses at most once. The link
    reads the text of that one record, never the snapshot's. `path` is the snapshot's: a cached
    record holds an empty one."""

    __slots__ = ("file", "link", "tracer")

    def __init__(self, link: Any, file: int, path: str) -> None:
        super().__init__()
        self.link = link
        self.file = file
        self.tracer: Tracer = NULL_TRACER
        dict.__setitem__(self, "path", path)

    def load(self, key: str) -> Any:
        load_field(self.file)
        text = self.link.raw(self.file, key)
        value = orjson.loads(text) if text is not None else ABSENT
        dict.__setitem__(self, key, value)
        return value

    def touch(self) -> None:
        """Notes a read of this record's file in the running item."""
        if self.tracer.frames:
            self.tracer.note_file(self.file)

    # A record is keyed by field name: a key that is not a str has no field to load.
    def get(self, key: str, default: Any = None) -> Any:  # ty: ignore[invalid-method-override]
        if self.tracer.frames:
            self.tracer.note_file(self.file)
        value = dict.get(self, key, ABSENT)
        if value is ABSENT and not dict.__contains__(self, key):
            value = self.load(key)
        return default if value is ABSENT else value

    def __getitem__(self, key: str) -> Any:
        value = self.get(key, ABSENT)
        if value is ABSENT:
            raise KeyError(key)
        return value

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and self.get(key, ABSENT) is not ABSENT

    def __iter__(self) -> Iterator[str]:
        self.touch()
        return iter(self.link.keys(self.file))

    def __len__(self) -> int:
        self.touch()
        return len(self.link.keys(self.file))


class NativeStore:
    """The records over the link: path -> record, in fact order."""

    def __init__(self, link: Any, paths: list[str]) -> None:
        self.records: dict[str, NativeRecord] = {path: NativeRecord(link, i, path) for i, path in enumerate(paths)}
        statuses = link.statuses()
        for record in self.records.values():
            status = statuses[record.file]
            dict.__setitem__(record, "status", ABSENT if status is None else status)

    def forget_decoded(self) -> None:
        """Drops every record's decoded keys but its path and status. A later read decodes the
        key again from the record's text, to an equal value."""
        for record in self.records.values():
            if dict.__len__(record) <= 2:
                continue
            path, status = dict.get(record, "path"), dict.get(record, "status")
            dict.clear(record)
            dict.__setitem__(record, "path", path)
            dict.__setitem__(record, "status", status)


class ModuleValues(dict[str, object]):
    """A module table's `values`, decoded from the record's assigns when a pack first reads them:
    most tables packs ask for are read for their names only."""

    def __init__(self, record: Mapping[str, Any] | None) -> None:
        super().__init__()
        self.record = record

    def load(self) -> None:
        if self.record is not None:
            record, self.record = self.record, None
            self.update((name, row["v"]) for name, row in module_assigns(record).items())

    def get(self, key: object, default: Any = None) -> Any:
        self.load()
        return super().get(key, default)

    def __getitem__(self, key: str) -> object:
        self.load()
        return super().__getitem__(key)

    def __contains__(self, key: object) -> bool:
        self.load()
        return super().__contains__(key)

    def __iter__(self) -> Iterator[str]:
        self.load()
        return super().__iter__()

    def __len__(self) -> int:
        self.load()
        return super().__len__()

    def items(self) -> Any:
        self.load()
        return super().items()


def table_form(table: ModuleTable | None) -> object:
    """A table as the answer of its read: its names, not the values its record holds."""
    if table is None:
        return None
    return (table.path, table.is_package, table.names, table.star_imports, table.lazy)


class TracedModuleIndex:
    """The link's module index (src/link/paths.rs), each answer a read: of the listing, by module
    or path. Repo files win over site-packages, `.py` over `.pyi` and a package over a module of
    the same name in its directory, as CPython imports it; a directory with modules but no
    `__init__` is a namespace package: it exists and has no path."""

    def __init__(self, link: Any) -> None:
        modules, named, stubs, heads = link.module_index()
        tracer = NULL_TRACER
        self.path_of: TracedMap[str, str] = TracedMap(tracer, "module-path", {m: path for m, path, _, _ in modules})
        self.module_of: TracedMap[str, str] = TracedMap(tracer, "path-module", dict(named))
        self.stub_of: dict[str, str] = dict(stubs)
        self.repo_heads = frozenset(heads)
        self.repo_modules = {module: path for module, path, _, site in modules if not site}
        self.exists_read = TracedQuery(tracer, "module-exists", link.module_exists, plain=True)
        self.package_read = TracedQuery(tracer, "module-package", link.module_is_package, plain=True)
        self.reads: list[Traced] = [self.path_of, self.module_of, self.exists_read, self.package_read]

    def exists(self, module: str) -> bool:
        """A module or a namespace package of this name."""
        return self.exists_read(module)

    def is_file_module(self, module: str) -> bool:
        return module in self.path_of

    def is_package(self, module: str) -> bool:
        return self.package_read(module)


class NativeTables(Tables):
    """Module tables from the link: the link built them for resolution already. `values` comes
    from the record, because the link keeps no assigned values."""

    def __init__(self, link: Any, store: NativeStore, index: TracedModuleIndex) -> None:
        super().__init__(store, index)
        self.link = link
        self.table_read = TracedQuery(NULL_TRACER, "table", super().get, table_form, plain=True)

    def build(self, module: str) -> ModuleTable | None:
        found = self.link.table(module)
        if found is None:
            return None
        is_package, names, stars, lazy = found
        table = ModuleTable(module, self.index.path_of.get(module), is_package)
        table.names = dict(names)
        table.star_imports = stars
        table.lazy = dict(lazy)
        table.values = ModuleValues(self.record(module))
        return table

    def get(self, module: str) -> ModuleTable | None:
        """A module's table, a read of its names; its `values` come from the module's record,
        whose reads note the file."""
        table = self.table_read(module)
        if table is not None and self.table_read.tracer.frames:
            record: Any = self.record(module)
            if record is not None:
                record.touch()
        return table


class NativeFileScope(FileScope):
    """A FileScope whose bindings live in the link. Name lookups at its sites go to the link
    (`NativeContext`); the record-derived parts load when a pack reads them."""

    def __init__(self, scope: int, path: str, module: str, is_package: bool, record: NativeRecord, bits: int) -> None:
        self.scope = scope
        self.path = path
        self.module = module
        self.is_package = is_package
        self.record = record  # type: ignore[assignment]
        self.base_contexts = context_sets()[bits]
        self.context_sets: dict[tuple[int, bool], frozenset[Context]] = {}

    def touch(self) -> None:
        """Notes a read of the file: what these properties keep comes from its facts."""
        record: Any = self.record
        record.touch()

    @property
    def defs(self) -> list[dict]:  # type: ignore[override]
        self.touch()
        return self.kept_defs

    @cached_property
    def kept_defs(self) -> list[dict]:
        return self.record.get("defs", [])

    @property
    def def_scopes(self) -> tuple[list[str], bytes]:
        """The link's qualified names and flags of the defs (`Link.def_scopes`), so no def
        decodes for a site's scope name or contexts."""
        self.touch()
        return self.kept_def_scopes

    @cached_property
    def kept_def_scopes(self) -> tuple[list[str], bytes]:
        record: Any = self.record
        return record.link.def_scopes(self.scope)

    @property
    def qualnames(self) -> list[str]:  # type: ignore[override]
        return self.def_scopes[0]

    @property
    def in_function(self) -> list[bool]:  # type: ignore[override]
        self.touch()
        return self.kept_in_function

    @cached_property
    def kept_in_function(self) -> list[bool]:
        return [bool(flags & IN_FUNCTION) for flags in self.def_scopes[1]]

    def is_function_scope(self, scope: int) -> bool:
        if scope == -1:
            return False
        flags = self.def_scopes[1][scope]
        return not flags & IS_CLASS or bool(flags & IN_FUNCTION)

    def site(self, scope: int, line: int, column: int) -> Site:
        return Site(self.path, self.module, self.scope_name(scope), line, column)

    def scope_name(self, scope: int) -> str:
        return MODULE_SCOPE if scope == -1 else self.qualnames[scope]


class Entities:
    """Entity ids and hits from the link's (module, symbol) pairs."""

    def __init__(self, maker: EdgeMaker) -> None:
        self.maker = maker

    def entity(self, pair: tuple[str, str]) -> EntityId:
        return self.maker.entity(pair[0], pair[1])

    def hit(self, found: Hits | None) -> Hit | None:
        if found is None:
            return None
        kind, chain = found
        return Hit(tuple(self.entity(pair) for pair in chain), kind)


class NativeResolver:
    """The resolver packs call (`PackReader.resolver`), answered by the link."""

    def __init__(self, link: Any, entities: Entities) -> None:
        self.entities = entities
        tracer = NULL_TRACER
        self.names = TracedQuery(tracer, "resolve-name", link.resolve_name)
        self.dotted = TracedQuery(tracer, "resolve-dotted", link.resolve_dotted, tuple, plain=True)
        self.values = TracedQuery(tracer, "resolve-value", link.resolve_value)
        self.classes = TracedQuery(tracer, "resolve-class", link.resolve_class)

    def traced(self) -> list[Traced]:
        return [self.names, self.dotted, self.values, self.classes]

    def resolve_name(self, module: str, name: str) -> Hit | None:
        return self.entities.hit(self.names(module, name))

    def resolve_dotted(self, dotted: str) -> tuple[Hit | None, list[str]]:
        found, rest = self.dotted(dotted)
        return self.entities.hit(found), rest

    def resolve_value(self, module: str, value: object) -> Hit | None:
        return self.entities.hit(self.values(module, value))

    def resolve_class(self, module: str, value: object) -> EntityId | None:
        found = self.classes(module, value)
        return self.entities.entity(found) if found is not None else None


class NativeClassIndex:
    """Class ancestry packs ask for: MROs over resolved bases, answered by the link."""

    def __init__(self, link: Any, entities: Entities, store: NativeStore, paths: list[str]) -> None:
        self.entities = entities
        self.store = store
        self.paths = paths
        tracer = NULL_TRACER
        self.locations = TracedQuery(tracer, "located", link.located, self.location_form)
        self.bases_read = TracedQuery(tracer, "bases", link.bases)
        self.mro_read = TracedQuery(tracer, "mro", link.mro)
        self.subclass_read = TracedQuery(tracer, "is-subclass", link.is_subclass)

    def traced(self) -> list[Traced]:
        return [self.locations, self.bases_read, self.mro_read, self.subclass_read]

    def location_form(self, found: tuple[int, int] | None) -> object:
        return None if found is None else (self.paths[found[0]], found[1])

    def located(self, ref: EntityId) -> tuple[NativeRecord, int] | None:
        found = self.locations(ref.module, ref.symbol)
        if found is None:
            return None
        file, idx = found
        return self.store.records[self.paths[file]], idx

    def node(self, ref: EntityId) -> dict | None:
        found = self.located(ref)
        return found[0]["defs"][found[1]] if found is not None else None

    def bases(self, ref: EntityId) -> list[EntityId]:
        return [self.entities.entity(pair) for pair in self.bases_read(ref.module, ref.symbol)]

    def mro(self, ref: EntityId) -> list[EntityId]:
        return [self.entities.entity(pair) for pair in self.mro_read(ref.module, ref.symbol)]

    def is_subclass(self, ref: EntityId, qualified: str) -> bool:
        return self.subclass_read(ref.module, ref.symbol, qualified)


class NativeContext:
    """The lookups packs call at sites of native file scopes. A site's def index and line name a
    place in one content of its file, so a lookup's read is keyed by the path and that content's
    key (`keys`): asked again where the file has other content, it does not hold. A lookup reads
    the file's bindings, so it notes the file too, and an item that looked up a site of a file
    with no content key is not stored."""

    def __init__(
        self, link: Any, entities: Entities, scope_of: dict[str, FileScope], keys: Mapping[str, str | None]
    ) -> None:
        self.link = link
        self.entities = entities
        self.scope_of = scope_of
        self.keys = keys
        tracer = NULL_TRACER
        self.values = TracedQuery(tracer, "value-lookup", self.ask_value)
        self.chains = TracedQuery(tracer, "chain-lookup", self.ask_chain, tuple)

    def traced(self) -> list[Traced]:
        return [self.values, self.chains]

    def scope_at(self, path: str, content: str | None) -> Any:
        """The scope of `path` while the file still has `content`."""
        if self.keys.get(path) != content:
            raise KeyError(f"{path} has other content than the site was read from")
        return self.scope_of[path]

    def ask_value(self, path: str, content: str | None, value: object, at_scope: int, line: int) -> Any:
        scope = self.scope_at(path, content)
        return self.link.value_lookup(scope.scope, value, at_scope, line)

    def ask_chain(self, path: str, content: str | None, chain: str, at_scope: int, line: int) -> Any:
        scope = self.scope_at(path, content)
        return self.link.chain_lookup(scope.scope, chain, at_scope, line)

    def lookup(self, found: tuple[str, Hits | None, bool]) -> Lookup:
        surface, hit, local = found
        return Lookup(surface, self.entities.hit(hit), local)

    def value_lookup(self, scope: FileScope, value: object, at_scope: int, line: int) -> Lookup | None:
        assert isinstance(scope, NativeFileScope)
        scope.touch()
        found = self.values(scope.path, self.keys.get(scope.path), value, at_scope, line)
        return self.lookup(found) if found is not None else None

    def chain_lookup(self, scope: FileScope, chain: str, at_scope: int, line: int) -> tuple[Lookup, list[str]]:
        assert isinstance(scope, NativeFileScope)
        scope.touch()
        found, rest = self.chains(scope.path, self.keys.get(scope.path), chain, at_scope, line)
        return self.lookup(found), rest


class NativeBuild:
    """What packs read of one snapshot: index, tables, resolver, classes, files. `extracted_by` names what made the facts (the
    extractor and its options); a pack's per-file cache keys on it (`fact_digest`)."""

    def __init__(
        self, config: CoreConfig, link: Any, external: Mapping[str, str], maker: EdgeMaker, extracted_by: str = ""
    ) -> None:
        self.config = config
        self.link = link
        self.extracted_by = extracted_by
        self.external = dict(external)
        paths: list[str] = link.paths()
        self.paths = paths
        self.store = NativeStore(link, paths)
        self.index = TracedModuleIndex(link)
        self.first_party = FirstParty(config.first_party or self.index.repo_heads)
        self.tables = NativeTables(link, self.store, self.index)
        entities = Entities(maker)
        self.resolver = NativeResolver(link, entities)
        self.classes = NativeClassIndex(link, entities, self.store, paths)
        plan = link.scope_plan()
        self.files = Scopes(
            (
                NativeFileScope(scope, paths[file], module, is_package, self.store.records[paths[file]], bits)
                for scope, (file, module, is_package, bits) in enumerate(link.scopes())
            ),
            plan,
        )
        self.scope_of = self.files.paths
        excluded = [
            s for s in self.files if not self.first_party.contains(s.module) or dict.get(s.record, "status") != "ok"
        ]
        self.import_owners: dict[tuple[str, ...], list[str]] = {}
        self.excluded = [s.path for s in excluded]
        self.party = self.files.without(excluded)
        hit = bool(plan and plan[0])
        count("scope_index_hit", int(hit))
        count(
            "scope_index_rows",
            0 if hit else len(self.files),
        )

        self.content_keys: dict[str, str | None] = dict(zip(paths, link.blob_keys(), strict=True))
        self.context = NativeContext(link, entities, self.scope_of, self.content_keys)
        self.bodies_cache: dict[str, RecordBodies] = {}

    def party_files(self, roots: tuple[str, ...] | None) -> Scopes:
        if roots is None:
            return self.party
        return self.party.subset(roots)

    def dependencies(self, queries: list[tuple[str, str]]) -> list[list[str]]:
        requests = []
        imports: dict[int, list[str]] = {}
        for i, (kind, key) in enumerate(queries):
            if kind == "importing":
                (names,) = orjson.loads(key)
                paths = self.import_owners.get(tuple(names))
                if paths is None:
                    paths = sorted({self.paths[file] for file, _ in self.link.import_rows_named(names)})
                imports[i] = paths + ["\0import/" + name for name in names]
            elif kind in ("table", "resolve-dotted"):
                requests.append((kind, key, None))
            elif kind in ("value-lookup", "chain-lookup"):
                path, content, value, at, line = orjson.loads(key)
                scope = self.context.scope_at(path, content)
                requests.append((kind, scope.module, (scope.scope, value, at, line)))
            else:
                module, argument, *_ = orjson.loads(key)
                requests.append((kind, module, argument))
        found = iter(self.link.resolution_sources(requests) if requests else [])
        return [imports[i] if i in imports else next(found) for i in range(len(queries))]

    def trace_with(self, tracer: Tracer) -> None:
        """Notes what packs read of this build on `tracer`, the run's pack memo's: the files by
        id and content key, and each query the build answers."""
        tracer.files = FileKeysMap(self.paths, self.content_keys)
        if tracer.subscriptions:
            tracer.dependencies = self.dependencies
            if self.link.sparse_consumers():
                tracer.prefetch = self.link.prefetch_queries
            tracer.files.import_spellings = self.link.import_spellings
            tracer.files.modules = self.index.module_of
            tracer.files.heads = sorted(self.index.repo_heads)
            tracer.files.excluded = self.excluded
        for record in self.store.records.values():
            record.tracer = tracer
        reads = [*self.index.reads, self.tables.table_read]
        reads += [*self.resolver.traced(), *self.classes.traced(), *self.context.traced()]
        for read in reads:
            read.tracer = tracer
            read.answer_reads()

    def bodies(self, record: Mapping[str, Any]) -> RecordBodies:
        if isinstance(record, NativeRecord):
            record.touch()
        path = record["path"]
        found = self.bodies_cache.get(path)
        if found is None:
            found = self.bodies_cache[path] = RecordBodies(record)
        return found

    def forget_decoded(self) -> None:
        """Drops the decoded records and the bodies over them (`NativeStore.forget_decoded`)."""
        self.store.forget_decoded()
        self.bodies_cache.clear()

    def release(self) -> None:
        """Drops what packs read, once the pack phase ends (D23): the decoded records, the
        tables and file scopes over them, and the link's fact rows. Rules read edges, symbols
        and scopes only. The objects may sit in reference cycles, which no collector frees in a
        native run (`batch_mode`), so their contents are cleared here."""
        for record in self.store.records.values():
            dict.clear(record)
        self.store.records.clear()
        self.tables.cache.clear()
        self.import_owners.clear()
        self.party.clear()
        self.files.clear()
        self.scope_of.clear()
        self.content_keys.clear()
        self.bodies_cache.clear()
        self.link.release_facts()
