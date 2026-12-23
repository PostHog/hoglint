"""Ordered scope subsets shared across steps of a pack plan."""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Collection, Iterable
from typing import TYPE_CHECKING, Any, cast

from hoglint.core.sites import FileScope
from hoglint.core.work import visit_scopes
from hoglint.model import Context

if TYPE_CHECKING:
    from hoglint.plugins import PackReader


ScopePlan = tuple[bool, list[int], list[int], list[list[int]], list[int]]


class Scopes(list[FileScope]):
    """Positions follow discovery, including multiple paths for one module."""

    def __init__(self, rows: Iterable[FileScope], plan: ScopePlan | None = None) -> None:
        super().__init__(rows)
        self.paths: dict[str, FileScope] = {}
        self.duplicates: dict[str, list[FileScope]] = {}
        self.last: dict[str, FileScope] = {}
        self.rank: dict[str, int] = {}
        self.ids: list[int] = []
        self.by_file: dict[int, FileScope] = {}
        # Positions can be shared across edits. Objects and their record
        # handles belong to this particular native link.
        if plan is not None:
            _, winners, names, duplicates, tests = plan
            self.paths = {s.path: s for s in self}
            self.rank = dict(zip(self.paths, range(len(self)), strict=True))
            self.ids = [cast(Any, s.record).file for s in self]
            self.by_file = dict(zip(self.ids, self, strict=True))
            self.names = [self[i].module for i in names]
            self.last = {self[i].module: self[i] for i in winners}
            self.tests = {self[i].path: self[i] for i in tests}
            self.order = {self[i].path: rank for rank, i in enumerate(winners)}
            self.duplicates = {self[group[0]].module: [self[i] for i in group] for group in duplicates}
            return
        for pos, scope in enumerate(self):
            self.paths[scope.path] = scope
            self.rank[scope.path] = pos
            if scope.module in self.last:
                self.duplicates.setdefault(scope.module, [self.last[scope.module]]).append(scope)
            self.last[scope.module] = scope
            record: Any = scope.record
            self.ids.append(record.file)
            self.by_file[record.file] = scope
        # The last definition wins but retains its module's first position.
        self.names = sorted(self.last)
        self.tests = {s.path: s for s in self.last.values() if Context.TEST in s.base_contexts}
        self.order = {s.path: i for i, s in enumerate(self.last.values())}

    def group(self, module: str) -> list[FileScope]:
        return self.duplicates[module] if module in self.duplicates else [self.last[module]]

    def ordered(self, rows: Iterable[FileScope]) -> list[FileScope]:
        result = sorted(rows, key=lambda s: self.rank[s.path])
        visit_scopes(len(result))
        return result

    def select(self, names: Collection[str], *, paths: bool = False) -> list[FileScope]:
        if paths:
            return self.ordered(self.paths[p] for p in names if p in self.paths)
        return self.ordered(s for name in names if name in self.last for s in self.group(name))

    def subset(self, roots: tuple[str, ...]) -> Scopes:
        # Exact modules and their dotted descendants form separate
        # ranges (other spellings can precede the dot). Merge overlaps
        # before choosing the smaller side of the selection.
        names = self.names
        ranges = []
        for root in roots:
            if root in self.last:
                at = bisect_left(names, root)
                ranges.append((at, at + 1))
            ranges.append((bisect_left(names, root + "."), bisect_left(names, root + "/")))
        excluded = []
        end = 0
        for left, right in sorted(ranges):
            if end < left:
                excluded.append((end, left))
            end = max(end, right)
        if end < len(names):
            excluded.append((end, len(names)))
        if not excluded:
            return self
        if sum(b - a for a, b in excluded) * 2 >= len(names):
            keep = {m for a, b in ranges for m in names[a:b]}
            return Scopes(self.select(keep))
        return self.without([s for a, b in excluded for m in names[a:b] for s in self.group(m)])

    def without(self, excluded: list[FileScope]) -> Scopes:
        # A failed record may remove just the first or the last path
        # for a module. Only the former can change discovery order.
        if not excluded:
            return self
        out = Scopes(())
        out.paths = self.paths.copy()
        out.duplicates = self.duplicates.copy()
        out.by_file = self.by_file.copy()
        out.rank = self.rank.copy()
        out.last = self.last.copy()
        out.order = self.order.copy()
        out.tests = self.tests.copy()
        visit_scopes(len(excluded))
        for scope in excluded:
            del out.paths[scope.path]
            del out.rank[scope.path]
            record: Any = scope.record
            del out.by_file[record.file]
        reorder = False
        for module in {s.module for s in excluded}:
            old = self.group(module)
            rows = [s for s in old if s.path in out.paths]
            old_winner = old[-1]
            del out.order[old_winner.path]
            out.tests.pop(old_winner.path, None)
            if len(rows) > 1:
                out.duplicates[module] = rows
            else:
                out.duplicates.pop(module, None)
            if not rows:
                del out.last[module]
                continue
            reorder |= rows[0] is not old[0]
            winner = rows[-1]
            out.last[module] = winner
            out.order[winner.path] = self.order[old_winner.path]
        out.names = [m for m in self.names if m in out.last]
        if reorder:
            ordered = sorted(out.last, key=lambda m: out.rank[out.group(m)[0].path])
            out.last = {m: out.last[m] for m in ordered}
        if self.duplicates:
            out.order = {s.path: i for i, s in enumerate(out.last.values())}
            out.tests = {s.path: s for s in out.last.values() if Context.TEST in s.base_contexts}
        out.extend(out.paths.values())
        out.ids = list(out.by_file)
        return out

    def clear(self) -> None:
        super().clear()
        self.paths.clear()
        self.rank.clear()
        self.duplicates.clear()
        self.names.clear()
        self.ids.clear()
        self.by_file.clear()
        self.last.clear()
        self.tests.clear()
        self.order.clear()


def matching(files: list[FileScope], names: Collection[str], *, paths: bool = False) -> list[FileScope]:
    if isinstance(files, Scopes):
        return files.select(names, paths=paths)
    visit_scopes(len(files))
    return [s for s in files if (s.path if paths else s.module) in names]


def indexed(files: list[FileScope]) -> dict[str, FileScope]:
    if isinstance(files, Scopes):
        return files.paths
    visit_scopes(len(files))
    return {s.path: s for s in files}


def party(reader: PackReader, roots: tuple[str, ...] | None = None) -> list[FileScope]:
    files = reader.files
    # Keep whole file reads inside a memoized frame. Outside it the
    # native build already selected valid first-party records.
    if isinstance(files, Scopes) and not reader.tracer.keeps():
        built: Any = reader
        return built.build.party_files(roots)
    visit_scopes(len(files))
    return [
        s
        for s in files
        if s.record.get("status") == "ok"
        and reader.first_party.contains(s.module)
        and (roots is None or any(s.module == r or s.module.startswith(r + ".") for r in roots))
    ]
