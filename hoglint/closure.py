"""What `hoglint watched` adds to the watched sets for its readers (format 2): each group's closure
and the group graph, both read from the dependents map of the same run (`hoglint map`).

- **The closure.** Code outside a group runs more of the group than the files it imports: each
  of those files runs what it imports in turn, and the `__init__.py` of every package above it.
  So a group's closure is its watched files, every file of the group that code outside the group
  imports, and every file of the group reached from those by an import inside the group or as a
  package `__init__.py` above one. The map holds every import, a function-local one too.
  Each path in it also brings the other paths it runs through (`SnapshotPaths.linked`).
- **The group graph.** Group -> the groups whose files its files import, over the level's groups
  only: a file in no group of the level (core, say) is no node and routes no edge. A group is a
  node when one of its files imports or is imported, so a reader can tell "no importers" from
  "not read".

A file's group here is where it sits: the group of the zone root above it (`[zones] within`).
A module that the group label puts in a group but that sits under no root, such as a product's
package outside the product directory, is in no group here, like core. A file of the closure
that sits in another group brings the files it imports inside that group; one in core brings none.
"""

from __future__ import annotations

import posixpath
from collections.abc import Callable, Iterable

from hoglint.ledger.listing import FILE_MODES, LINK_MODE, MAX_LINK_HOPS


class SnapshotPaths:
    """Paths of one snapshot resolved as the operating system resolves them on disk, never out
    of the snapshot."""

    def __init__(self, modes: dict[str, str], texts: dict[str, str], directories: frozenset[str]) -> None:
        self.modes = modes
        self.texts = texts
        self.directories = directories

    def is_link(self, path: str) -> bool:
        return self.modes.get(path) == LINK_MODE

    def real(self, path: str) -> str | None:
        """Every part of `path` resolved through links; None when a part is missing, a link
        loops or leads out of the snapshot."""
        done: list[str] = []
        pending = [part for part in path.split("/") if part not in ("", ".")]
        hops = 0
        while pending:
            part = pending.pop(0)
            if part == "..":
                if not done:
                    return None
                done.pop()
                continue
            here = "/".join([*done, part])
            if self.is_link(here):
                hops += 1
                text = self.texts[here]
                if hops > MAX_LINK_HOPS or text.startswith("/"):
                    return None
                pending = [*(p for p in text.split("/") if p not in ("", ".")), *pending]
                continue
            if here in self.directories:
                done.append(part)
                continue
            if self.modes.get(here) in FILE_MODES and not pending:
                done.append(part)
                continue
            return None
        return "/".join(done)

    def real_location(self, path: str) -> str | None:
        """Where `path` itself sits once the directories above it are resolved; None when one
        of them does not resolve."""
        directory, name = posixpath.split(path)
        if not directory:
            return name
        real = self.real(directory)
        if real is None:
            return None
        return posixpath.join(real, name) if real else name

    def linked(self, path: str) -> list[str]:
        """The other paths `path` runs through: each hop of a link chain, and the real location of
        `path` and of each hop, which a linked directory on the way makes another path. A change
        to any of them changes what `path` runs: an intermediate link retargets the chain, a
        deleted last hop leaves it dangling. Hops resolve by text against the link's directory,
        so a dangling chain still names its deleted file. A file in no linked directory and no
        link has none; a hop out of the snapshot ends the chain."""
        found: list[str] = []
        current = path
        location = self.real_location(current)
        hops = 0
        while location is not None:
            found.append(location)
            if hops == MAX_LINK_HOPS or not self.is_link(location):
                break
            hops += 1
            current = posixpath.normpath(posixpath.join(posixpath.dirname(current), self.texts[location]))
            if current == ".." or current.startswith("../") or posixpath.isabs(current):
                break
            found.append(current)
            location = self.real_location(current)
        return [linked for linked in dict.fromkeys(found) if linked != path]


class ImportClosure:
    """The closure of each group's watched set and the group graph, from one run's import pairs."""

    def __init__(
        self,
        pairs: Iterable[tuple[str, str]],
        group_of: Callable[[str], str | None],
        groups: Iterable[str],
        paths: SnapshotPaths,
    ) -> None:
        self.group_of = group_of
        self.groups = frozenset(groups)
        self.paths = paths
        self.imports_inside: dict[str, set[str]] = {}
        self.imported_from_outside: dict[str, set[str]] = {}
        self.imports: dict[str, set[str]] = {}
        for importer, imported in pairs:
            self.add(importer, imported)

    def add(self, importer: str, imported: str) -> None:
        importer_group = self.group_of(importer)
        imported_group = self.group_of(imported)
        if importer_group in self.groups:
            deps = self.imports.setdefault(importer_group, set())
            if imported_group in self.groups and imported_group != importer_group:
                deps.add(imported_group)
        if imported_group in self.groups:
            self.imports.setdefault(imported_group, set())
        if imported_group is None:
            return
        if importer_group == imported_group:
            self.imports_inside.setdefault(importer, set()).add(imported)
        else:
            self.imported_from_outside.setdefault(imported_group, set()).add(imported)

    def packages_above(self, path: str, group: str) -> list[str]:
        """The `__init__.py` of each package above `path` that is in `group` and in the snapshot."""
        found = []
        directory = posixpath.dirname(path)
        while directory:
            init = f"{directory}/__init__.py"
            if init != path and self.group_of(init) == group and self.paths.real(init) is not None:
                found.append(init)
            directory = posixpath.dirname(directory)
        return found

    def closure(self, group: str, watched: Iterable[str]) -> list[str]:
        reached: set[str] = set()
        queue = [*watched, *self.imported_from_outside.get(group, ())]
        while queue:
            path = queue.pop()
            if path in reached:
                continue
            reached.add(path)
            queue.extend(self.imports_inside.get(path, ()))
            queue.extend(self.packages_above(path, group))
        for path in list(reached):
            reached.update(self.paths.linked(path))
        return sorted(reached)

    def graph(self) -> dict[str, list[str]]:
        return {group: sorted(deps) for group, deps in sorted(self.imports.items())}
