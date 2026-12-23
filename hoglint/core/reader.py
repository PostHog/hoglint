"""The pack reader (`hoglint.plugins.PackReader`) over the native build and its candidate queries.

While an item runs (hoglint/core/memo.py), each query notes what it read: a file's facts when its
answer comes from that file alone, else the question and its answer.
"""

from __future__ import annotations

import fnmatch
from bisect import bisect_left
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from functools import cached_property
from typing import TYPE_CHECKING, Any

from hoglint.core.memo import NULL_TRACER, PackMemo, TracedQuery, digest, edge_form, key_of, parts_of
from hoglint.core.postings import Scopes, matching
from hoglint.core.records import RecordBodies
from hoglint.core.sites import FileScope
from hoglint.core.symbols import Tables
from hoglint.core.work import visit_scopes
from hoglint.model import Edge, EntityId
from hoglint.native.build import NativeBuild, TracedModuleIndex
from hoglint.native.queries import NativePackQueries
from hoglint.plugins import AttributeUse, EdgeBatch, PackReader

if TYPE_CHECKING:
    from hoglint.native.queries import Words


def targets_key(targets: Collection[EntityId]) -> str:
    return digest(sorted(str(target) for target in targets))


def edge_forms(edges: list[Edge]) -> list[tuple[object, ...]]:
    return [edge_form(edge) for edge in edges]


def import_rows_form(found: list[tuple[FileScope, Sequence[Any]]]) -> object:
    return [(scope.path, list(row)) for scope, row in found]


def entity_names(found: list[EntityId]) -> object:
    return [str(ref) for ref in found]


class BuildReader:
    """What a pack reads of one snapshot. `memo` is the run's pack memo, None when it is off;
    `tracer` is its tracer, or one that notes nothing."""

    def __init__(self, build: NativeBuild, queries: NativePackQueries, memo: PackMemo | None = None) -> None:
        self.build = build
        self.queries = queries
        if isinstance(queries, NativePackQueries):
            queries.memo = memo
        self.scopes = build.files
        self.record_paths = list(build.store.records)
        self.index: TracedModuleIndex = build.index
        self.first_party = build.first_party
        self.tables: Tables = build.tables
        self.resolver = build.resolver
        self.classes = build.classes
        self.context = build.context
        self.external = build.external
        self.records_read = 0
        self.memo = memo
        self.tracer = tracer = memo.tracer if memo is not None else NULL_TRACER
        records = build.store.records
        self.record_read = TracedQuery(tracer, "record", records.__contains__, plain=True)
        self.listing = TracedQuery(tracer, "listing", self.listing_answer, plain=True)
        self.importing_read = TracedQuery(tracer, "importing", queries.importing, import_rows_form)
        self.subclasses_read = TracedQuery(tracer, "subclasses", queries.subclasses, entity_names, plain=True)
        for read in (self.record_read, self.listing, self.importing_read, self.subclasses_read):
            read.answer_reads()

        self.children = TracedQuery(tracer, "direct-files", self.directory, plain=True)
        self.matching_modules = TracedQuery(tracer, "matching-modules", self.matches, plain=True)
        self.children.answer_reads()
        self.matching_modules.answer_reads()

    @cached_property
    def ordered_paths(self) -> list[str]:
        return sorted(self.record_paths)

    def directory(self, folder: str) -> list[str]:
        prefix = folder + "/" if folder else ""
        paths = self.ordered_paths
        lo = bisect_left(paths, prefix)
        hi = bisect_left(paths, folder + "0") if folder else len(paths)
        return [p for p in paths[lo:hi] if "/" not in p[len(prefix) :]]

    def matches(self, pattern: str) -> list[str]:
        # Record the ordered matching set including the empty answer.
        # Paths of its members are separate module lookups.
        return sorted(m for m in dict.keys(self.index.path_of) if fnmatch.fnmatchcase(m, pattern))

    def listing_answer(self, which: str) -> object:
        if which == "files":
            return [(scope.path, scope.module) for scope in self.scopes]
        return self.record_paths

    # A listing read outside an item or memo entry is not noted: it has a verifier, so no check
    # needs its answer noted first, and its digest is costly.
    @property
    def files(self) -> list[FileScope]:
        if self.tracer.keeps():
            self.listing.note("files")
        return self.scopes

    @property
    def paths(self) -> list[str]:
        if self.tracer.keeps():
            self.listing.note("paths")
        return self.record_paths

    def record(self, path: str) -> Mapping[str, Any]:
        """One file's whole record: the escape hatch, counted."""
        self.records_read += 1
        self.record_read(path)
        return self.build.store.records[path]

    def note_file(self, scope: FileScope) -> None:
        """A read of one file's facts. Only the native engine traces, and its records have a file id."""
        if self.tracer.frames:
            record: Any = scope.record
            self.tracer.note_file(record.file)

    def bodies(self, record: Mapping[str, Any]) -> RecordBodies:
        return self.build.bodies(record)  # type: ignore[arg-type]

    def edges_to(self, kind: str, targets: Collection[EntityId]) -> list[Edge]:
        found = self.queries.edges_to(kind, targets)
        tracer = self.tracer
        if tracer.frames:
            tracer.note(f"edges-to@{tracer.step_name}", key_of(kind, targets_key(targets)), found, edge_forms)
        return found

    def track_batch(self) -> None:
        """A claim fold subscribes to one batch. Keep its verified order
        for binding the positions in the saved result."""
        self.batch: list[Edge] = []
        step = self.tracer.step_name

        def spelled(key: str) -> object:
            kind, names = parts_of(key)
            self.batch = self.queries.edges_spelled(kind, names)
            return edge_forms(self.batch)

        def inside(key: str) -> object:
            kind, paths = parts_of(key)
            self.batch = self.queries.edges_in(kind, [self.scopes.paths[p] for p in paths])
            return edge_forms(self.batch)

        self.tracer.answer_with(f"edges-spelled@{step}", spelled)
        self.tracer.answer_with(f"edges-in@{step}", inside)

    def edges_spelled(self, kind: str, names: Collection[str]) -> list[Edge]:
        found = self.queries.edges_spelled(kind, names)
        self.batch = found
        tracer = self.tracer
        if tracer.frames:
            tracer.note(f"edges-spelled@{tracer.step_name}", key_of(kind, sorted(names)), found, edge_forms)
        return found

    def edges_in(self, kind: str, scopes: Iterable[FileScope]) -> list[Edge]:
        scopes = list(scopes)
        found = self.queries.edges_in(kind, scopes)
        self.batch = found
        tracer = self.tracer
        if tracer.frames:
            key = key_of(kind, [scope.path for scope in scopes])
            tracer.note(f"edges-in@{tracer.step_name}", key, found, edge_forms)
        return found

    def batch_to(self, kind: str, targets: Collection[EntityId], columns: Sequence[str]) -> EdgeBatch:
        found = self.queries.batch_to(kind, targets, columns)
        tracer = self.tracer
        if tracer.frames:
            key = key_of(kind, targets_key(targets), list(columns))
            tracer.note(f"batch-to@{tracer.step_name}", key, [found.columns[name] for name in columns])
        return found

    def calls_named(
        self, scopes: Iterable[FileScope], kind: str, names: Collection[str]
    ) -> Iterator[tuple[FileScope, list[list]]]:
        if isinstance(scopes, Scopes) and not self.tracer.keeps():
            return self.queries.calls_named(scopes, kind, names)
        scopes = list(scopes)
        if self.tracer.keeps():
            visit_scopes(len(scopes))
            for scope in scopes:
                self.note_file(scope)
        return self.queries.calls_named(scopes, kind, names)

    def may_mention(self, scope: FileScope, kinds: Iterable[str], words: Words) -> bool:
        self.note_file(scope)
        return self.queries.may_mention(scope, kinds, words)

    def has_rows(self, scope: FileScope, kind: str) -> bool:
        self.note_file(scope)
        return self.queries.has_rows(scope, kind)

    def fact_digest(self, record: Any, kinds: Iterable[str]) -> str | None:
        if self.tracer.frames:
            self.tracer.note_file(record.file)
        return self.queries.fact_digest(record, kinds)

    def uses_to(
        self, scopes: Iterable[FileScope], targets: Collection[EntityId]
    ) -> Iterator[tuple[FileScope, list[AttributeUse]]]:
        if isinstance(scopes, Scopes) and not self.tracer.keeps():
            return self.queries.uses_to(scopes, targets)
        scopes = list(scopes)
        visit_scopes(len(scopes))
        found = dict(self.queries.uses_to(scopes, targets))
        # No one answers `uses-to` again, and outside an item or memo entry no one keeps the read.
        if self.tracer.keeps():
            wanted = targets_key(targets)
            for scope in scopes:
                uses = found.get(scope, [])
                self.tracer.note("uses-to", key_of(scope.path, wanted), [repr(use) for use in uses])
        return iter([(scope, found[scope]) for scope in scopes if scope in found])

    def importing(self, names: Collection[str]) -> list[tuple[FileScope, Sequence[Any]]]:
        return self.importing_read(sorted(set(names)))

    def rows(self, scope: FileScope, kind: str) -> list[Any]:
        self.note_file(scope)
        return self.queries.rows(scope, kind)

    def imported_modules(self, scope: FileScope) -> list[str]:
        self.note_file(scope)
        return self.queries.imported_modules(scope)

    def subclasses(self, qualified: str) -> list[EntityId]:
        return self.subclasses_read(qualified)


class CallSites:
    """Discover current positions eagerly and open arguments only for selected callers."""

    def __init__(self, reader: PackReader, files: list[FileScope], names: Collection[str]) -> None:
        self.reader = reader
        self.names = names
        self.positions: dict[str, list[int]] = {}
        if isinstance(reader, BuildReader) and isinstance(files, Scopes):
            for file, pos in reader.queries.link.call_positions("calls", sorted(names)):
                scope = files.by_file.get(file)
                if scope is not None:
                    self.positions.setdefault(scope.path, []).append(pos)
        else:
            for scope, rows in reader.calls_named(files, "calls", names):
                self.positions[scope.path] = list(range(len(rows)))
        self.files = matching(files, self.positions, paths=True)

    def at(self, scope: FileScope) -> list[list]:
        return next((rows for _, rows in self.reader.calls_named([scope], "calls", self.names)), [])
