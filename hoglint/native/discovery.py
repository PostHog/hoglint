"""Persist ordered discovery answers, including empty results and their dependencies."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from hoglint.core.memo import PackMemo, StepMemo, part_of
from hoglint.core.postings import Scopes
from hoglint.core.subscriptions import Inputs, Pages, stamp
from hoglint.core.work import pack_work


class Discovery:
    def __init__(
        self,
        memo: PackMemo,
        inputs: Inputs,
        name: str,
        question: str | None,
        targets: list[tuple[str, str]],
        files: Scopes,
    ) -> None:
        self.targets = sorted("\0target/" + m + "\0" + s for m, s in targets)
        self.memo = memo
        self.inputs = inputs
        self.files = files
        self.classes = name == "classes"
        self.question = stamp(["paths-v2", question, [] if self.classes else inputs.files.heads])
        self.pages = Pages(StepMemo(name, memo.policy, memo.store, None, memo.tracer), ".discover." + name)

    def plan(self) -> set[str] | None:
        meta = self.pages.read("meta")
        if self.question != meta.get("question") or self.inputs.before != meta.get("input"):
            return None
        owners = set(self.inputs.listed)
        changed = self.inputs.changed | (set(self.targets) ^ set(meta["targets"]))
        self.pages.load("read/" + part_of(path) for path in changed)
        for path in changed:
            posting = self.pages.read("read/" + part_of(path))
            owners.update(posting.get(path, {}))
        # Deleting or adding a package, source or stub can promote or
        # demote another owner of the same dotted name.
        if self.classes and self.inputs.listed:
            for path in self.inputs.changed:
                if path.startswith("\0module/"):
                    module = path[8:]
                    if module in self.files.last:
                        owners.update(s.path for s in self.files.group(module))
        return owners

    def withdraw(self, key: str) -> None:
        pages = self.pages
        for path in pages.edit("owner/" + part_of(key)).pop(key, ()):
            readers = pages.edit("read/" + part_of(path))[path]
            del readers[key]
        pages.edit("hits/" + part_of(key)).pop(key, None)

    def update(self, rows: list[Any], cold: bool) -> None:
        pages = self.pages
        if cold:
            pages.old.clear()
            pages.next.clear()
            pages.cache.clear()
        for owner, reads, classes, uses in rows:
            key = self.files[owner].path
            pages.edit("owner/" + part_of(key))[key] = reads
            for path in reads:
                pages.edit("read/" + part_of(path)).setdefault(path, {})[key] = True
            if classes or uses:
                pages.edit("hits/" + part_of(key))[key] = classes or uses
        pages.replace("meta", {"input": self.inputs.identity, "question": self.question, "targets": self.targets})

    def selected(self, owners: set[str]) -> list[int]:
        ranks = self.files.rank
        indices = []
        pages = self.pages
        pages.load("owner/" + part_of(path) for path in owners)
        pages.load(
            "read/" + part_of(source)
            for path in owners
            for source in pages.read("owner/" + part_of(path)).get(path, ())
        )
        for path in owners:
            self.withdraw(path)
            if path in ranks:
                scope = self.files.paths[path]
                if not self.classes or self.files.group(scope.module)[0].path == path:
                    indices.append(ranks[path])
        return sorted(indices)

    def apply(self, ask: Callable[[list[int] | None], list[Any]]) -> list[tuple[int, list[Any]]]:
        plan = self.plan()
        if plan is None:
            pack_work("whole_discovery")
            rows = ask(None)
        else:
            owners = self.selected(plan)
            rows = ask(owners) if owners else []
        pack_work("discovery_owners", len(rows))
        if plan is not None:
            self.pages.load("read/" + part_of(source) for _, sources, _, _ in rows for source in sources)
        self.update(rows, plan is None)
        hits = {name for name in self.pages.old.keys() | self.pages.dirty if name.startswith("hits/")}
        self.pages.load(hits)
        found = sorted((self.files.rank[path], v) for page in hits for path, v in self.pages.read(page).items())
        self.memo.written.append(self.pages.written())
        return found
