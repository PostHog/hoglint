"""The commit and refreshed files with a call that a pack turns into an edge a focused check cannot
make.

A focused check runs no pack (docs/research/focused-design.md section 4, step 7). One pack step reads a call of a
loader whose first argument names a setting (`load(settings.NAME)`) and makes it a `dotted-path`
edge from the caller to what the setting's value names, which every rule that reads dotted paths
judges. Without that edge a staged call reads as clean, and the index's rows of an edited file
that holds one read as gone. So a commit with such a call in one of its files, or in a stale file
the check refreshes, is handed off (`LOADER_REASON`): to a first run when the index lacks the
file's staged blob, as only a first run stores the setting the call names, which a later commit
may change alone; else to the full check.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from hoglint.facts import FactNeeds

# Why a focused check hands such a commit off (`HandOff`).
LOADER_REASON = "a call that loads what a setting names"
# Where a `calls` row holds the callee and the arguments.
CALLEE = 5
ARGUMENTS = 6
# Where an `imports` row holds the imported name and its alias (`from m import name as alias`).
IMPORTED_NAME = 6
ALIAS = 7


class LoaderCalls:
    """Finds the files that hold a call a pack may read as a load by setting name.

    The loaders are the callees the active packs watch through import aliases
    (`FactNeeds.watch_aliased`): the extractor writes a `calls` row for each call of one, under its
    own name or an alias the file imports it as. The test is a superset of the pack step's, which
    also needs the argument's head to be the settings object and the callee to resolve to a loader.
    It resolves no name, so it holds over a link that installed only some views."""

    def __init__(self, records: Mapping[str, Mapping[str, Any]], needs: FactNeeds | None) -> None:
        self.records = records
        loaders = needs.watch_aliased if needs is not None else frozenset()
        self.names = frozenset(loader.rpartition(".")[2] for loader in loaders)

    def callee_names(self, record: Mapping[str, Any]) -> set[str]:
        """The names a call of a loader can be written with in the file: a loader's own, and each
        alias the file imports one as."""
        names = set(self.names)
        for row in record.get("imports", ()):
            if row[IMPORTED_NAME] in self.names and row[ALIAS]:
                names.add(row[ALIAS])
        return names

    @staticmethod
    def names_an_attribute(argument: object) -> bool:
        """A first argument written `head.NAME`, the only form the step reads a setting from. A
        string literal is core's own `dotted-path` edge, and a computed value (`?`) is not read."""
        if not isinstance(argument, str) or argument.startswith("?"):
            return False
        head, _, name = argument.rpartition(".")
        return bool(head and name)

    def holds_one(self, record: Mapping[str, Any]) -> bool:
        written = [
            row[CALLEE].rpartition(".")[2]
            for row in record.get("calls", ())
            if row[ARGUMENTS] and self.names_an_attribute(row[ARGUMENTS][0])
        ]
        if not written:
            return False
        names = self.callee_names(record)
        return any(name in names for name in written)

    def files(self, paths: Iterable[str]) -> list[str]:
        """The paths of `paths` whose facts hold such a call, in path order."""
        if not self.names:
            return []
        out: list[str] = []
        for path in sorted(paths):
            record = self.records.get(path)
            if record is not None and self.holds_one(record):
                out.append(path)
        return out
