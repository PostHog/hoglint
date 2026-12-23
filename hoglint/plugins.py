"""Extension points: packs make edges, providers set labels, coverage adapters read outside input lists.

Generic code (cli, labels, rules) only looks plugins up here by name. A pack is a directory
of `hoglint/packs/` with its `pack.toml`; it registers its plugins when its module is imported,
and a config's `extends = ["hoglint:<name>"]` is the one way to import it.

The pack API (D22): a pack reads one snapshot through a `PackReader` and writes what it makes
into a `PackSink`. A pack never copies an edge core made: it refines it by handle.
"""

from __future__ import annotations

import importlib
import posixpath
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol

from hoglint.ledger.listing import WorktreeListing
from hoglint.model import Edge, EntityId
from hoglint.project_python import ProjectPython

if TYPE_CHECKING:
    from hoglint.core.memo import PackMemo, Tracer
    from hoglint.core.modules import FirstParty
    from hoglint.core.records import RecordBodies
    from hoglint.core.sites import FileScope, Lookup
    from hoglint.core.symbols import Tables
    from hoglint.ledger.cache import RunStores
    from hoglint.native.build import TracedModuleIndex
    from hoglint.native.queries import Words


@dataclass(frozen=True, slots=True)
class ProducerFailure:
    """A producer that could not run, and the edge kinds it would have made."""

    reason: str
    kinds: frozenset[str]


@dataclass(frozen=True, slots=True)
class Refinement:
    """Fields a producer sets on an edge it did not make, found by the edge's handle. The edge
    stays one edge, and every rule sees it with these fields. A field left None is not set;
    `attrs` are added after the edge's own and may not change one it has."""

    handle: int
    shape: str | None = None
    shape_detail: str | None = None
    attrs: tuple[tuple[str, str], ...] = ()


class EdgeBatch(NamedTuple):
    """Projected candidate edges: their handles, and per requested column one value per edge.
    Columns: `path`, `module`, `scope`, `line`, `column`, `surface`, `target` (EntityId or None),
    `producer`, and `attr:<name>` ("" when the edge has no such attr)."""

    handles: list[int]
    columns: dict[str, list[Any]]


@dataclass(frozen=True, slots=True)
class AttributeUse:
    """A name used through attributes (`a.b.Model.objects`) whose chain reaches one of a
    query's targets: where (`scope` is the def index, -1 at module level), how often, and the
    lookup of the chain."""

    scope: int
    line: int
    column: int
    count: int
    found: Lookup


class PackReader(Protocol):
    """What a pack reads of one snapshot. Bulk reads are candidate queries; `record` is the
    escape hatch for one file's whole record, and the run counts its uses (`records_read`).

    `memo` is the run's pack memo, None when it is off, and `tracer` notes what the running item
    reads (hoglint/core/memo.py): the memo's tracer, or one that notes nothing."""

    @property
    def files(self) -> list[FileScope]:
        """The analyzed files, in order."""
        ...

    @property
    def paths(self) -> list[str]:
        """Every record's path, analyzed or not, third-party files included."""
        ...

    index: TracedModuleIndex
    first_party: FirstParty
    tables: Tables
    resolver: Any  # resolve_name, resolve_dotted, resolve_value, resolve_class
    classes: Any  # located, node, bases, mro, is_subclass
    context: Any  # value_lookup, chain_lookup at a file scope's sites
    external: dict[str, str]
    records_read: int
    memo: PackMemo | None
    tracer: Tracer

    def record(self, path: str) -> Mapping[str, Any]: ...

    def note_file(self, scope: FileScope) -> None:
        """Notes a read of one file's facts in the running item."""
        ...

    def bodies(self, record: Mapping[str, Any]) -> RecordBodies: ...

    def edges_to(self, kind: str, targets: Collection[EntityId]) -> list[Edge]: ...

    def edges_spelled(self, kind: str, names: Collection[str]) -> list[Edge]: ...

    def edges_in(self, kind: str, scopes: Iterable[FileScope]) -> list[Edge]:
        """Edges of `kind` whose site is in one of the files, in graph order."""
        ...

    def batch_to(self, kind: str, targets: Collection[EntityId], columns: Sequence[str]) -> EdgeBatch: ...

    def calls_named(
        self, scopes: Iterable[FileScope], kind: str, names: Collection[str]
    ) -> Iterator[tuple[FileScope, list[list]]]: ...

    def may_mention(self, scope: FileScope, kinds: Iterable[str], words: Words) -> bool: ...

    def has_rows(self, scope: FileScope, kind: str) -> bool: ...

    def fact_digest(self, record: Any, kinds: Iterable[str]) -> str | None: ...

    def uses_to(
        self, scopes: Iterable[FileScope], targets: Collection[EntityId]
    ) -> Iterator[tuple[FileScope, list[AttributeUse]]]: ...

    def importing(self, names: Collection[str]) -> list[tuple[FileScope, Sequence[Any]]]: ...

    def rows(self, scope: FileScope, kind: str) -> list[Any]: ...

    def imported_modules(self, scope: FileScope) -> list[str]: ...

    def subclasses(self, qualified: str) -> list[EntityId]: ...


@dataclass(frozen=True, slots=True)
class SymbolView:
    """What a pack's symbol hooks read of one link (`Pack`): the pack's reader of it, outside any
    pack step, so no memo notes a read, and `trace`, what the link's resolver reads to answer
    questions (`Link.resolution_trace`): per question, each (kind, module, name) it looked up,
    found or not."""

    reader: PackReader
    link: Any

    def trace(self, questions: Sequence[tuple[str, str, Any]]) -> list[list[tuple[str, str, str]]]:
        """Each question is (kind, module, arguments), as `Link.resolution_trace` takes it."""
        return self.link.resolution_trace(list(questions))


class PackSink(Protocol):
    """Where a pack puts what it makes. Each call carries one producer's batch."""

    def add_edges(self, producer: str, edges: Sequence[Edge], pack: str, items: Sequence[tuple[str, int]] = ()) -> None:
        """`pack` is the pack whose step made the edges and `items` the (item, edges) runs of
        the step's items, in order: both are part of an edge's address (D254)."""

    def refine(self, producer: str, kinds: frozenset[str], refinements: Refinements) -> None:
        """Applies the batch, or none of it when it sets a field another producer set apart:
        then `producer` fails for `kinds`."""
        ...

    def refine_staged(self, producer: str, kinds: frozenset[str], staged: Any) -> None:
        """Applies refinements a link producer judged, as `refine` does."""
        ...

    def add_symbols(self, facts: Mapping[str, Mapping[str, str]], pack: str = "") -> None:
        """`pack` is the pack whose step wrote the facts, "" when core adds them."""
        ...

    def fail(self, producer: str, failure: ProducerFailure) -> None: ...


def conflict_text(name: str, handle: int, producer: str | None, value: str) -> str:
    """One field a refinement would set apart, as a producer failure names it: `producer` set it
    to `value`, or, with no producer, the edge has `value` there."""
    if producer is None:
        return f"{name} of edge {handle} (the edge has {value!r})"
    return f"{name} of edge {handle} ({producer} set {value!r})"


@dataclass(frozen=False, slots=True)
class Refinements:
    """Refinements as columns, one row per refined edge, in the order they apply: what a sink
    takes, so a producer that refines many edges makes no object per edge."""

    handles: list[int] = field(default_factory=list)
    shapes: list[str | None] = field(default_factory=list)
    details: list[str | None] = field(default_factory=list)
    attrs: list[tuple[tuple[str, str], ...]] = field(default_factory=list)

    def add(
        self, handle: int, shape: str | None = None, detail: str | None = None, attrs: tuple[tuple[str, str], ...] = ()
    ) -> None:
        self.handles.append(handle)
        self.shapes.append(shape)
        self.details.append(detail)
        self.attrs.append(attrs)

    def extend(self, other: Refinements) -> None:
        self.handles.extend(other.handles)
        self.shapes.extend(other.shapes)
        self.details.extend(other.details)
        self.attrs.extend(other.attrs)

    def __len__(self) -> int:
        return len(self.handles)

    def row(self, at: int) -> Refinement:
        return Refinement(self.handles[at], self.shapes[at], self.details[at], self.attrs[at])


@dataclass(frozen=True, slots=True)
class Failed:
    """A failure a step records while it still returns its output: the step's producer fails
    for the failure's kinds, and the step's edges still count."""

    failure: ProducerFailure


@dataclass(frozen=True, slots=True)
class SymbolFacts:
    """Symbol facts a step writes, by symbol name."""

    facts: Mapping[str, Mapping[str, str]]


@dataclass(frozen=True, slots=True)
class StagedRefinements:
    """Refinements a link producer judged, held in the link that judged
    them until applied there once: their strings are that link's, and applying them empties
    them, so no Python object is made per refined edge. They apply as the step's producer, for
    the step's kinds."""

    staged: Any


# What a step records besides its edges and refinements, in the order it records them.
Note = Failed | SymbolFacts | StagedRefinements


@dataclass(frozen=True, slots=True)
class StepOutput:
    """What one producer step made, as a value. `apply` is the one way it reaches a sink: its
    notes in order, then its edges as one batch, then its refinements as another, so a batch
    the link refuses fails the producer after its edges count. A step that failed whole has a
    `failure`, and no edges or refinements: one that raised or whose dependency failed has no
    notes either, and one whose note raised as it applied keeps the notes applied before it."""

    producer: str
    kinds: frozenset[str]
    # The pack whose step made it: part of each edge's address (D254).
    pack: str
    notes: tuple[Note, ...] = ()
    edges: Sequence[Edge] = ()
    refinements: Refinements = field(default_factory=Refinements)
    failure: ProducerFailure | None = None
    # The (item, edges) runs of `edges`, in order: an edge's item is part of its address (D254).
    items: tuple[tuple[str, int], ...] = ()

    def apply_note(self, note: Note, sink: PackSink) -> None:
        match note:
            case Failed():
                sink.fail(self.producer, note.failure)
            case SymbolFacts():
                sink.add_symbols(note.facts, self.pack)
            case StagedRefinements():
                sink.refine_staged(self.producer, self.kinds, note.staged)
            case _:
                raise TypeError(f"{self.producer} made a note no sink applies: {type(note).__name__}")

    def apply_batches(self, sink: PackSink) -> None:
        """The edges as one batch, then the refinements as another."""
        if self.edges:
            sink.add_edges(self.producer, self.edges, self.pack, self.items)
        if self.refinements:
            sink.refine(self.producer, self.kinds, self.refinements)

    def apply(self, sink: PackSink) -> None:
        for note in self.notes:
            self.apply_note(note, sink)
        if self.failure is not None:
            sink.fail(self.producer, self.failure)
            return
        self.apply_batches(sink)


@dataclass(slots=True)
class PackOutput:
    """A pack's step outputs in the order they reached the sink. Folded onto a fresh link of the
    same snapshot, they give the graph of the run; staged refinements are the one part bound to
    the link that judged them."""

    steps: list[StepOutput] = field(default_factory=list)

    def apply(self, sink: PackSink) -> None:
        for step in self.steps:
            step.apply(sink)


class PackStore(Protocol):
    """A cache a pack keeps between runs, one blob per name, which the shell opens and owns
    (`hoglint.source.DirectoryPackStore`). It is a cache (D28): `read` gives None for a miss,
    an OSError from `read` or `write` goes to `fail`, and the pack goes on without it."""

    def read(self, name: str) -> bytes | None: ...

    def write(self, name: str, data: bytes) -> None: ...

    def fail(self, what: str, error: OSError) -> None: ...


class MemoryPackStore:
    """A pack store that keeps its blobs for one process: tests, and runs with no cache."""

    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}

    def read(self, name: str) -> bytes | None:
        return self.blobs.get(name)

    def write(self, name: str, data: bytes) -> None:
        self.blobs[name] = data

    def fail(self, what: str, error: OSError) -> None:
        """Memory raises no OSError, so nothing reaches here."""


@dataclass(frozen=True, slots=True)
class PackServices:
    """What a pack reads besides the snapshot: the bytes of its policy files, by the path its
    section names, and its store between runs. Both come from the shell before the pack runs."""

    files: Mapping[str, bytes]
    store: PackStore = field(default_factory=MemoryPackStore)

    def policy(self, path: str) -> bytes:
        """The bytes of one policy file; a path the section does not name is missing."""
        found = self.files.get(path)
        if found is None:
            raise FileNotFoundError(f"{path}: the pack holds no policy file there")
        return found


class Pack(Protocol):
    """A framework or repo pack: reads its config section and one snapshot, and writes edges,
    refinements, symbol facts and failures into the sink.

    A pack, a provider or an adapter that imports an installed distribution declares
    `distributions: tuple[str, ...]` (import names). The run summary key covers their code like
    `[discovery] external` packages (see `Framework` in ledger/envelope.py).

    A pack reads no file but the policy files its `policy_file_keys` name (the section keys that
    hold a path). `produce` gets their bytes in `services` (`PackServices`), by the path the
    section it gets names, and reads nothing from disk.

    A pack whose row in one module can move when another module changes, with no trace of that
    read, declares `whole_modules(section) -> tuple[str, ...]`: the module names and fnmatch globs
    it reads as one unit. The predictor (hoglint/native/predict.py) predicts all of them when one
    changes.

    A pack whose framework reads every string of some modules as a dotted path (settings
    modules) declares `path_modules(section) -> tuple[str, ...]`: their names and `*` globs. Core
    reads a string there that names a module as a `dotted-path` edge wherever it stands.

    A pack that writes a symbol fact on every run from the whole tree, where the fact can sit in
    another file than what it was read from, declares `whole_symbol_kinds(section) ->
    tuple[str, ...]`: the `kind` facts of those symbols. The predictor compares every symbol of
    such a kind in both trees.

    A quick check runs no pack, so it reads the symbol facts a first run wrote. A pack that writes
    symbol facts tells it which commits may move one with three hooks, each given a `SymbolView`
    of a link (hoglint/focused/symbols.py):
    - `symbol_context(section, view) -> Any`: on a first run, the JSON data its digests read;
    - `symbol_reads(section, view, paths) -> dict[str, list[list[str]]]`: per file of `paths`
      (every file when None), the (module, token) pairs that answering the file's own part of the
      facts reads in other modules' bindings;
    - `symbol_inputs(section, view, context, wanted, paths) -> dict[str, dict[str, str]]`: per
      file of `paths` (every file it reads in when None), a digest of each part of what the facts
      read in the file, where `wanted` maps a module to the tokens any file's reads name in it. A
      file the facts read nothing in has none.
    Equal digests for a commit's files must mean equal facts: the quick check sends a commit
    whose digests differ to a first run. Such a pack also declares `symbol_fields:
    frozenset[str]`, the fact keys its digests cover. A fact a served rule reads that a pack writes
    with no hooks, or that its `symbol_fields` leave out, can move with any file: the quick check
    then sends every commit that changes a file to a first run.

    A pack whose refinements set attributes on core edges of its `refined_kinds` declares
    `refined_attributes: frozenset[str]`. A quick check runs no pack, so those edges read the
    attributes as absent there. A rule that reads one is still judged, and a row of it that blocks
    goes to the full check; a rule that selects by any other attribute of the pack's vocabulary
    waits for the push (hoglint/focused/evaluate.py)."""

    name: str  # the config section it owns, named after the pack
    allowed_keys: frozenset[str]
    edge_kinds: frozenset[str]  # kinds of the edges only it makes (see ProducerStep); a failure marks these incomplete
    # Kinds of the edges it refines but does not make (see ProducerStep). A failure of the whole
    # pack marks these incomplete too: a rule that reads them would judge edges without the
    # pack's fields, such as a settings key, and so get another answer, not an unknown.
    refined_kinds: frozenset[str]

    def produce(
        self, section: Mapping[str, Any], reader: PackReader, sink: PackSink, services: PackServices
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class Provided:
    """A provider value with the detail `hoglint explain` shows next to it (which file line set it)."""

    value: Any
    detail: str = ""


class Provider(Protocol):
    """Fills label fields from files outside the code (owners files, CODEOWNERS, provenance).

    `values` maps output names to values (plain, or wrapped in `Provided`). A provider may declare
    `outputs: tuple[str, ...]`; one with a single output fills every field its `sets` lists, and
    otherwise each output fills the field of the same name unless `sets` renames it. It declares
    `distributions` as a pack does, and `open` fails when one of them is not installed.

    `inputs` declares the files `open` reads, as path patterns relative to the repo root (`**`
    spans directories, `*` and `?` stay in one segment). The run summary key covers those files.
    In a run of a git tree, `root` holds exactly those files, so a read of any other file fails.

    A provider may declare `path_options`: the options that name a file or a file name it reads.
    Each holds one path, a string, unless the provider also lists it in `path_lists`: a list of
    strings. The config refuses a value of another type, a value that is absolute or leaves the
    repo after normalizing, and any declared input that does, so a run reads nothing outside the
    scanned tree (`TreePath`).
    """

    use: str  # the `use = "..."` name in a [[provider]] or [providers.*] entry
    allowed_options: frozenset[str]

    def inputs(self, options: Mapping[str, Any]) -> tuple[str, ...]: ...

    def open(self, options: Mapping[str, Any], root: Path) -> Any: ...

    def values(self, handle: Any, path: str) -> Mapping[str, Any]: ...


class CoverageAdapter(Protocol):
    """Answers whether an outside input list (for example a build tool's task inputs) watches a
    path. It declares `inputs` as a provider does; to ask whether the snapshot holds a file it
    does not read, it calls `RunFiles.holds`. In a run it may ask that only about a path its
    `inputs`, a source pattern or another declared input covers, so the answer is in the run's
    key; any other question fails the run. An adapter may also have `open_run(options, files)`,
    which the shell calls in place of `open` with the run's files (`RunFiles`), so the adapter can
    answer from an answer stored under `plugin_key` before `plugin_root` writes the files it reads.

    `narrowed` answers a level's `claimed_by`: the file that narrows the inputs which decide for
    the files in `directory` ("" for the repo root), or None where they watch every file or no
    input list applies."""

    name: str
    allowed_options: frozenset[str]

    def inputs(self, options: Mapping[str, Any]) -> tuple[str, ...]: ...

    def open(self, options: Mapping[str, Any], root: Path) -> Any: ...

    def covered(self, handle: Any, path: str) -> tuple[bool, str]: ...

    def narrowed(self, handle: Any, directory: str) -> str | None: ...


def importable(plugin: object) -> None:
    """Lets a plugin that declares `distributions` import them from the project's environment,
    which may not be the one hoglint runs in (hoglint/project_python.py)."""
    distributions = tuple(getattr(plugin, "distributions", ()))
    if distributions:
        ProjectPython.current().make_importable(distributions)


def open_coverage(adapter: CoverageAdapter, options: Mapping[str, Any], files: RunFiles) -> Any:
    """The adapter's handle for a run of `files`, through `open_run` when it has one."""
    importable(adapter)
    open_run = getattr(adapter, "open_run", None)
    if open_run is not None:
        return open_run(options, files)
    return adapter.open(options, plugin_root(files, adapter, options))


class TreePath:
    """A path a plugin reads from config stays inside the scanned tree: it is relative to the repo
    root, and normalizing it leaves no `..` at its head. A backslash counts as a separator, so a
    Windows-style path is judged the same way."""

    @staticmethod
    def leaves(path: str) -> bool:
        if PurePosixPath(path).is_absolute() or PureWindowsPath(path).anchor:
            return True
        normal = posixpath.normpath(path.replace("\\", "/"))
        return normal == ".." or normal.startswith("../")


def declared_inputs(plugin: object, options: Mapping[str, Any]) -> tuple[str, ...]:
    """The path patterns a provider or coverage adapter reads; none when it declares none."""
    inputs = getattr(plugin, "inputs", None)
    return tuple(inputs(options)) if inputs is not None else ()


class RunFiles(Protocol):
    """The files of one run's snapshot, as its plugins and rules read them: a git tree, or the
    working tree as git sees it (D40). Each plugin gets a directory of its own that holds exactly
    the files it declares (`plugin_root`); a question about a file no plugin reads, such as whether
    it exists, is answered from the snapshot's list of files (`holds`). The run owns it: nothing
    looks a snapshot up by its directory. `root` is the directory that stands for the snapshot,
    which a message may name. `stores` are the run's stores, which a plugin's answer store reads."""

    stores: RunStores

    @property
    def root(self) -> Path: ...

    def plugin_root(self, patterns: tuple[str, ...]) -> Path: ...

    def inputs_key(self, patterns: tuple[str, ...]) -> str: ...

    def holds(self, path: str) -> bool: ...

    def file(self, path: str) -> Path | None: ...

    def logical(self, text: str) -> str:
        """`text` with the run's scratch directories named by the snapshot's own paths."""
        ...


class DirectoryFiles:
    """A directory read as it is, for a run that stands for no snapshot (a test, `explain` of a
    directory): every plugin reads the directory itself, and whether it holds a path is answered
    from git's list of its working tree."""

    def __init__(self, root: Path, stores: RunStores | None = None) -> None:
        from hoglint.ledger.cache import RunStores  # noqa: PLC0415 - the cache module imports this one

        self.directory = root
        self.stores = stores or RunStores.of_environment()

    @property
    def root(self) -> Path:
        return self.directory

    def plugin_root(self, patterns: tuple[str, ...]) -> Path:
        return self.directory

    def inputs_key(self, patterns: tuple[str, ...]) -> str:
        """No blob ids name a directory's files, so no answer is stored under a key of them."""
        return ""

    def holds(self, path: str) -> bool:
        return WorktreeListing.of(self.directory).holds(path)

    def file(self, path: str) -> Path | None:
        """An absolute path is a file of its own policy root (`PolicyFiles.anchored`), read as it is."""
        found = self.directory / path
        return found if found.is_file() else None

    def logical(self, text: str) -> str:
        """The directory is the snapshot itself, so its paths are already the snapshot's."""
        return text


def plugin_root(files: RunFiles, plugin: object, options: Mapping[str, Any]) -> Path:
    """The directory `plugin` reads under `options`: exactly the files it declares."""
    return files.plugin_root(declared_inputs(plugin, options))


def plugin_key(files: RunFiles, plugin: object, options: Mapping[str, Any]) -> str:
    """A digest of the blob ids of what `plugin` reads under `options`, so an answer that depends
    only on those files can be stored under it; empty when the bytes of one of them are not in a
    blob, or the files stand for no snapshot."""
    return files.inputs_key(declared_inputs(plugin, options))


class Registry:
    """Plugins by name. One process-wide instance; registering a name twice is an error."""

    def __init__(self) -> None:
        self.packs: dict[str, Pack] = {}
        self.providers: dict[str, Provider] = {}
        self.coverage_adapters: dict[str, CoverageAdapter] = {}
        # A finding's headline by the kind of its edge, for the kinds a pack makes.
        self.headlines: dict[str, str] = {}

    @staticmethod
    def add(table: dict, name: str, plugin: object, kind: str) -> None:
        if name in table and table[name] is not plugin:
            raise ValueError(f"{kind} {name!r} is registered twice")
        table[name] = plugin

    def add_pack(self, pack: Pack) -> None:
        self.add(self.packs, pack.name, pack, "pack")

    def add_provider(self, provider: Provider) -> None:
        self.add(self.providers, provider.use, provider, "provider")

    def add_coverage_adapter(self, adapter: CoverageAdapter) -> None:
        self.add(self.coverage_adapters, adapter.name, adapter, "coverage adapter")

    def add_headlines(self, headlines: Mapping[str, str]) -> None:
        """Templates that word a finding on an edge of a kind the pack makes: `{src}`, `{dst}`,
        `{label}` and the edge's attrs by name."""
        for kind, template in headlines.items():
            self.add(self.headlines, kind, template, "headline of edge kind")


REGISTRY = Registry()


PACK_MODULE_PREFIX = "hoglint.packs."


def import_plugins(modules: Iterable[str]) -> list[str]:
    """Imports each module so it registers its plugins. One problem per module that fails."""
    problems: list[str] = []
    for module in dict.fromkeys(modules):
        try:
            importlib.import_module(module)
        except Exception as error:  # noqa: BLE001 - a broken plugin is a config error, reported with the rest
            problems.append(f"plugin module {module!r} does not import: {type(error).__name__}: {error}")
    return problems
