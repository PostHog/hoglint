"""Reverse pack subscriptions, committed with their ordered output shards.

One immutable manifest names the input snapshot against which its answers
were checked. Concurrent readers can miss an evicted part but never combine
two generations. The normal pack store publishes all manifests together.
"""

from __future__ import annotations

from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from functools import cached_property
from typing import Any

import orjson

from hoglint.core.memo import (
    FILE,
    FileKeysMap,
    ItemRun,
    StepMemo,
    StepStats,
    Tracer,
    Written,
    body_digest,
    decode_outputs,
    encode_body,
    part_of,
)
from hoglint.core.modules import ancestors
from hoglint.core.work import pack_work, reused_items

# These queries depend only on inventory under the memo's fixed policy.
INVENTORY = frozenset(
    {
        "module-path",
        "path-module",
        "module-exists",
        "module-package",
        "record",
        "matching-modules",
        "direct-files",
        "listing",
    }
)


# The layout of a step's subscription meta page; a page of another version is listed again.
META_VERSION = 3


def wake_changed(
    tracer: Tracer, stats: StepStats | None, kind: str, q: str, value: Any, owners: Iterable[str], dirty: set[str]
) -> None:
    """Wakes `owners`, which read `value` as the answer to `q`, when the answer now differs."""
    if tracer.current(kind, q) == value:
        return
    if stats is not None:
        stats.count_changed(kind, q)
    dirty.update(owners)


def stamp(value: object) -> str:
    return body_digest(orjson.dumps(value))


class Pages:
    def __init__(self, step: StepMemo, suffix: str) -> None:
        assert step.store is not None
        self.store = step.store
        self.key = step.key + suffix
        self.threads = step.threads
        found = self.store.manifest(self.key)
        self.used, self.old = found or (None, {})
        self.next = self.old.copy()
        self.cache: dict[str, dict[str, Any]] = {}
        self.dirty: set[str] = set()

    def load(self, names: Iterable[str]) -> None:
        want = {name: self.old[name] for name in names if name in self.old and name not in self.cache}
        if want:
            found = self.store.parts(sorted(set(want.values())))
            for name, key in want.items():
                self.cache[name] = found[key]["items"].copy()

    def read(self, name: str) -> dict[str, Any]:
        if name not in self.cache:
            self.load([name])
        return self.cache.setdefault(name, {})

    def edit(self, name: str) -> dict[str, Any]:
        self.dirty.add(name)
        return self.read(name)

    def replace(self, name: str, data: dict[str, Any]) -> None:
        self.dirty.add(name)
        self.cache[name] = data

    def written(self) -> Written:
        def encode(name: str) -> tuple[str, bytes]:
            return encode_body({"items": self.cache[name], "reads": []})

        names = []
        for name in sorted(self.dirty):
            if self.cache[name]:
                names.append(name)
            else:
                self.next.pop(name, None)
        # Large first images spend most of their time compressing independent
        # pages. Consume results in manifest order and leave small deltas serial.
        if self.threads > 1 and len(names) >= 64 and not self.old:
            with ThreadPoolExecutor(self.threads) as pool:
                encoded = list(pool.map(encode, names))
        else:
            encoded = list(map(encode, names))
        parts = {}
        for name, (key, body) in zip(names, encoded, strict=True):
            if self.old.get(name) != key:
                self.next[name] = key
                parts[key] = body
        return Written(self.key, self.next if self.next != self.old else None, parts, self.used)


class Inputs:
    """Compare file identities once, shared by every step including discovery.
    A stamp mismatch between a step and this snapshot forces direct checks.
    """

    def __init__(self, step: StepMemo, files: FileKeysMap, key: str) -> None:
        self.files = files
        self.unknown = None in files.keys.values()
        self.paths = stamp([files.paths, files.excluded])
        self.identity = stamp(files.keys)
        self.changed: set[str] = set()
        self.listed: set[str] = set()
        self.before = ""
        self.pages = self.shared(step, key)
        try:
            meta = self.pages.read("meta")
            same = meta.get("paths") == self.paths and meta.get("version") == META_VERSION
            if meta.get("version") == META_VERSION:
                if not same:
                    self.relist(meta)
                self.before = meta["id"]
            self.compare(files, same, meta)
            if self.before and self.changed and files.import_spellings is not None:
                # The old hit paths cover losses and value changes. A
                # new spelling wakes even a previously empty posting.
                added = files.import_spellings([p for p in self.changed if p in files.keys])
                self.changed.update("\0import/" + s for s in added)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            self.before = ""
            self.compare(files, False, {})

    @cached_property
    def changed_parts(self) -> set[str]:
        return {part_of(path) for path in self.changed}

    @staticmethod
    def shared(step: StepMemo, key: str) -> Pages:
        other = StepMemo("inputs", key, step.store, None, step.tracer)
        return Pages(other, ".inputs")

    def relist(self, meta: dict[str, Any]) -> None:
        files = self.files
        old: dict[str, str | None] = {}
        modules: dict[str, str] = {}
        pages = [str(i * 256) for i in range(len(meta["chunks"]))]
        self.pages.load(pages)
        for key in pages:
            page = self.pages.read(key)
            old.update(zip(page["paths"], page["keys"], strict=True))
            modules.update(zip(page["paths"], page["modules"], strict=True))
        self.listed = set(old) ^ set(files.paths)
        self.changed.update(self.listed)
        self.changed.update(p for p in files.paths if old.get(p) != files.keys.get(p))
        self.changed.update(set(meta["excluded"]) ^ set(files.excluded))
        # Module winners, stubs and missing lookups have independent
        # subscriptions. Only first or last descendants change a namespace.
        affected = {modules.get(p) or files.modules.get(p, "") for p in self.listed}
        prefixes = {p for m in affected for p in ancestors(m)}

        def present(names: Iterable[str]) -> set[str]:
            return {p for m in names for p in ancestors(m) if p in prefixes}

        if prefixes:
            affected.update(present(modules.values()) ^ present(files.modules.values()))
        affected.update(set(meta["heads"]) ^ set(files.heads))
        self.changed.update("\0module/" + m for m in affected if m)

    def compare(self, files: FileKeysMap, same: bool, meta: dict[str, Any]) -> None:
        if same and self.before == self.identity:
            return
        chunks = []
        for start in range(0, len(files.paths), 256):
            paths = files.paths[start : start + 256]
            current = [files.keys.get(p) for p in paths]
            token = stamp(current)
            chunks.append(token)
            if same and meta["chunks"][start // 256] == token:
                continue
            page = str(start)
            if same:
                old = self.pages.read(page)["keys"]
                self.changed.update(p for p, a, b in zip(paths, old, current, strict=True) if a != b)
            self.pages.replace(
                page, {"keys": current, "paths": paths, "modules": [files.modules.get(p, "") for p in paths]}
            )
        self.pages.replace(
            "meta",
            {
                "version": META_VERSION,
                "chunks": chunks,
                "id": self.identity,
                "paths": self.paths,
                "excluded": files.excluded,
                "heads": files.heads,
            },
        )


RESOLUTION = frozenset(
    {
        "importing",
        "located",
        "table",
        "is-subclass",
        "bases",
        "mro",
        "resolve-dotted",
        "resolve-class",
        "resolve-value",
        "resolve-name",
        "value-lookup",
        "chain-lookup",
    }
)


class Questions:
    """A changed resolver input wakes its questions, including failed lookups.
    Rebind sources even when the answer did not change, since the next edit
    might affect a different alias or re-export.
    """

    def __init__(self, memo: StepMemo, pages: Pages, inputs: Inputs) -> None:
        self.tracer = memo.tracer
        self.stats = memo.stats
        self.pages = pages
        self.inputs = inputs
        self.refresh: set[tuple[str, str]] = set()
        self.pin = False

    def select(self, meta: dict[str, Any]) -> None:
        self.pin = bool(meta.get("traced")) and meta["id"] == self.inputs.before
        if self.pin:
            self.pages.load("depends/" + part for part in self.inputs.changed_parts)
            for path in self.inputs.changed:
                for kind, questions in self.pages.read("depends/" + part_of(path)).get(path, {}).items():
                    self.refresh.update((kind, q) for q in questions)
        elif self.tracer.prefetch is not None:
            # Revalidation asks every saved resolution again. Group its
            # old sources into one read of the current snapshot.
            pages = [name for name in self.pages.old if name.startswith("depends/")]
            self.pages.load(pages)
            self.tracer.prefetch({p for page in pages for p in self.pages.read(page)})

    def check(self, meta: dict[str, Any], dirty: set[str]) -> None:
        self.select(meta)
        for name in self.pages.old:
            if not name.startswith("query/"):
                continue
            kind = name[6:]
            if (kind in INVENTORY or kind in self.tracer.inventory) and meta["paths"] == self.inputs.paths:
                continue
            if kind in self.tracer.public and self.tracer.public[kind] == meta["public"].get(kind):
                continue
            if kind in RESOLUTION and self.pin:
                queries = [q for k, q in self.refresh if k == kind]
            else:
                queries = list(self.pages.read(name))
                if kind in RESOLUTION:
                    self.refresh.update((kind, q) for q in queries)
            if kind == "importing":
                pack_work("import_checks", len(queries))
            pack_work("memo_queries", len(queries))
            for q in queries:
                value, owners = self.pages.read(name)[q]
                if kind in {"chain-lookup", "value-lookup"} and orjson.loads(q)[0] in self.inputs.changed:
                    dirty.update(owners)
                    continue
                wake_changed(self.tracer, self.stats, kind, q, value, owners, dirty)

    def update(self) -> bool:
        trace = self.tracer.dependencies
        if trace is None or self.inputs.unknown:
            return False
        if not self.pin:
            for name in list(self.pages.old):
                if name.startswith(("depends/", "sources/")):
                    self.pages.replace(name, {})
        # Re-evaluate the evidence even when the answer stayed equal. Only
        # subscriptions whose owner set changed need a reverse index edit.
        if self.pin:
            self.pages.load("sources/" + part_of(q) for _, q in self.refresh)
        ordered = sorted(self.refresh)
        pending = [(kind, q) for kind, q in ordered if q in self.pages.read("query/" + kind)]
        current = dict(zip(pending, trace(pending), strict=True)) if pending else {}
        changes = []
        for kind, q in ordered:
            name = "sources/" + part_of(q)
            old = self.pages.read(name).get(kind, {}).get(q)
            new = current.get((kind, q))
            if old == new:
                continue
            changes.append((kind, q, old or (), new or ()))
            group = self.pages.edit(name).setdefault(kind, {})
            if new is None:
                del group[q]
            else:
                group[q] = new
        if self.pin:
            self.pages.load(
                "depends/" + part_of(path) for _, _, old, new in changes for paths in (old, new) for path in paths
            )
        for kind, q, old, new in changes:
            for path in old:
                del self.pages.edit("depends/" + part_of(path))[path][kind][q]
            for path in new:
                group = self.pages.edit("depends/" + part_of(path)).setdefault(path, {})
                group.setdefault(kind, {})[q] = True
        return True


class Subscription:
    """The inverse table maps an answer to every key that observed it.
    Keep the forward list with its owner so replacements remove old readers.
    Only output pages feed the ordered fold, including losing claims.
    """

    def __init__(self, memo: StepMemo, inputs: Inputs, suffix: str) -> None:
        self.memo = memo
        self.inputs = inputs
        self.pages = Pages(memo, suffix)
        self.questions = Questions(memo, self.pages, inputs)
        self.meta: dict[str, Any] = {}
        self.maps = memo.tracer.maps()

        self.by_key: dict[str, Any] = {}
        self.ranks: dict[str, int] = {}
        self.order = ""

    def changes(self, keys: list[str]) -> set[str]:
        if not self.meta:
            return set(keys)
        dirty = set(self.meta.get("always", []))
        if self.meta["order"] != self.order:
            old = set(self.pages.read("members")["keys"])
            dirty.update(old.symmetric_difference(keys))
        names = [n for n in self.pages.old if n.startswith("out/")]
        self.pages.load(names)
        for name in names:
            for key, (rank, outputs, data) in self.pages.read(name).items():
                self.by_key[key] = (outputs, data)
                self.ranks[key] = rank
        self.questions.check(self.meta, dirty)
        self.wake(dirty, keys)
        return dirty

    def wake(self, dirty: set[str], keys: list[str]) -> None:
        for kind in self.meta["indexed"]:
            if kind == FILE and self.inputs.before == self.meta["id"]:
                changed = self.inputs.changed
            elif kind in self.maps:
                now = self.maps[kind]
                before = self.pages.read("map/" + kind)
                if before["default"] != now.default:
                    dirty.update(keys)
                    dirty.update(self.pages.read("members")["keys"])
                    return
                if before["digest"] == stamp(now.digests):
                    continue
                previous = self.pages.read("values/" + kind)
                changed = {p for p in previous.keys() | now.digests.keys() if previous.get(p, now.default) != now(p)}
            else:
                self.wake_queries(kind, dirty)
                continue
            if changed is self.inputs.changed:
                self.pages.load("reverse/" + kind + "/" + part for part in self.inputs.changed_parts)
            else:
                self.pages.load(self.index(kind, q) for q in changed)
            for q in changed:
                entry = self.pages.read(self.index(kind, q)).get(q)
                if entry is not None:
                    wake_changed(self.memo.tracer, self.memo.stats, kind, q, entry[0], entry[1], dirty)

    def wake_queries(self, kind: str, dirty: set[str]) -> None:
        """Wakes the owners of every stored query of `kind` whose answer changed."""
        for name in self.pages.old:
            if name.startswith("reverse/" + kind + "/"):
                for q, (wanted, owners) in self.pages.read(name).items():
                    wake_changed(self.memo.tracer, self.memo.stats, kind, q, wanted, owners, dirty)

    def index(self, kind: str, q: str) -> str:
        if kind == FILE or kind in self.maps:
            return "reverse/" + kind + "/" + part_of(q)
        return "query/" + kind

    def withdraw(self, dirty: set[str]) -> None:
        # Remove the old subscriptions as a group before changing any answer.
        for key in dirty:
            page = part_of(key)
            for name, q in self.pages.edit("owned/" + page).pop(key, ()):
                reverse = self.pages.edit(name)
                if name[6:] in RESOLUTION:
                    self.questions.refresh.add((name[6:], q))
                subscribers = reverse[q][1]
                del subscribers[key]
                if not subscribers:
                    del reverse[q]

    def stored(self, key: str) -> list[Any] | None:
        """The entry the memo keeps of an item that ran, or None: an item whose reads or output it
        cannot store has none, and runs again on every build (`always`)."""
        return self.memo.fresh.get(part_of(key), {}).get(key)

    def replace(self, dirty: set[str], keys: list[str]) -> None:
        indexed = set(self.meta.get("indexed", []))
        if dirty and self.pages.old:
            self.pages.load(name for key in dirty for name, _ in self.pages.read("owned/" + part_of(key)).get(key, ()))
            kept = [entry for key in keys if key in dirty and (entry := self.stored(key)) is not None]
            self.pages.load(self.index(kind, q) for reads, _, _ in kept for kind, q, _ in reads)
        self.withdraw(dirty)
        always = []
        for key in keys if dirty else ():
            if key not in dirty:
                continue
            page = part_of(key)
            stored = self.stored(key)
            if stored is None:
                always.append(key)
                continue
            reads, _, _ = stored
            owned = []
            for kind, q, value in reads:
                name = self.index(kind, q)
                if kind in RESOLUTION:
                    self.questions.refresh.add((kind, q))
                if name.startswith("reverse/"):
                    indexed.add(kind)
                entry = self.pages.edit(name).setdefault(q, [value, {}])
                if entry[0] != value:
                    raise ValueError("inconsistent read during one step")
                entry[1][key] = 1
                owned.append([name, q])
            self.pages.edit("owned/" + page)[key] = owned

        for kind in sorted(indexed):
            if kind == FILE:
                continue
            current = self.maps[kind]
            value = stamp(current.digests)
            if value != self.pages.read("map/" + kind).get("digest"):
                self.pages.replace("values/" + kind, current.digests)
            self.pages.replace("map/" + kind, {"digest": value, "default": current.default})
        if self.meta.get("order") != self.order:
            self.pages.replace("members", {"keys": keys})
        self.pages.replace(
            "meta",
            {
                "order": self.order,
                "indexed": sorted(indexed),
                **({"always": always} if always else {}),
                "public": self.memo.tracer.public.copy(),
                "traced": self.questions.update(),
                "id": self.inputs.identity,
                "paths": self.inputs.paths,
            },
        )

    def claims(self, keys: list[str], dirty: set[str], todo: list[str]) -> None:
        # Keep the losing claims too. Relisting changes positions, so
        # redistribute only populated rows under the new discovery order.
        if self.meta.get("order") != self.order:
            for name in self.pages.old:
                if name.startswith("out/"):
                    self.pages.replace(name, {})
            self.ranks = {k: i for i, k in enumerate(keys) if k in self.by_key or k in dirty}
            for key, (outputs, data) in self.by_key.items():
                if key not in dirty:
                    rank = self.ranks[key]
                    self.pages.edit("out/" + str(rank // 256))[key] = [rank, outputs, data]
        elif dirty:
            for rank, key in enumerate(keys):
                if key in dirty:
                    self.ranks.setdefault(key, rank)
        for key in todo:
            rank = self.ranks[key]
            page = self.pages.edit("out/" + str(rank // 256))
            stored = self.stored(key)
            if stored is None:
                page.pop(key, None)
            else:
                _, outputs, data = stored
                if data is not None or outputs:
                    page[key] = [rank, outputs, data]
                else:
                    page.pop(key, None)

    def apply(self, run: ItemRun, keys: list[str], kept: dict[str, Any]) -> list[tuple[str, list[Any]]]:
        output = []
        sparse = getattr(run.items, "sparse_claims", False)
        order = sorted(kept, key=self.ranks.__getitem__) if sparse else keys
        pack_work("claim_visits", len(order))
        for key in order:
            found = kept.get(key)
            if not sparse or (found and found[1] is not None):
                run.items.take(key, found[1] if found else None)
            if found and found[0]:
                output.append((key, found[0]))
        return output

    def run(self, run: ItemRun, keys: list[str], prepare: bool) -> list[tuple[str, list[Any]]]:
        try:
            self.order = stamp(keys)
            self.meta = self.pages.read("meta")
            stats = self.memo.stats
            dirty = self.changes(keys) if stats is None else stats.timed(True, lambda: self.changes(keys))
            # Decode and check before handing any value to a consumer. Corruption
            # or eviction at this point can still restart with full computation.
            kept = {key: (decode_outputs(value[0]), value[1]) for key, value in self.by_key.items() if key not in dirty}
            self.pages.load("owned/" + part_of(key) for key in dirty)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            pack_work("memo_damage")
            self.pages.old.clear()
            self.pages.cache.clear()
            self.pages.next.clear()
            self.meta = {}
            self.by_key.clear()
            self.ranks.clear()
            self.questions = Questions(self.memo, self.pages, self.inputs)
            kept = {}
            dirty = set(keys)
        todo = [key for key in keys if key in dirty] if dirty else []
        pack_work("memo_entries", len(dirty))
        reused_items(len(keys) - len(todo))
        if self.memo.stats is not None:
            self.memo.stats.reused += len(keys) - len(todo)
        if prepare:
            run.items.prepare(todo)
        for key in todo:
            result = run.run(key)
            kept[key] = (result.outputs, result.data)
        try:
            self.claims(keys, dirty, todo)
            self.replace(dirty, keys)
            self.memo.pending.append(self.pages.written())
            self.memo.carried.update(key for key in keys if key not in dirty)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            # No take has run yet. Recompute every claim in discovery order
            # without publishing this step's inconsistent subscriptions.
            pack_work("memo_uncached")
            if prepare:
                run.items.prepare(keys)
            self.ranks = {key: i for i, key in enumerate(keys)}
            kept = {}
            for key in keys:
                result = run.run(key)
                kept[key] = (result.outputs, result.data)
        return self.apply(run, keys, kept)


def replay(
    run: ItemRun, memo: StepMemo, inputs: Inputs, suffix: str, keys: list[str], prepare: bool
) -> list[tuple[str, list[Any]]]:
    sub = Subscription(memo, inputs, suffix)
    if sub.pages.used:
        memo.hit = True
    return sub.run(run, keys, prepare)


def keyed(run: ItemRun, memo: StepMemo, inputs: Inputs) -> list[tuple[str, list[Any]]]:
    out = []
    for key in run.items.folds():
        out.extend(replay(run, memo, inputs, ".fold." + stamp(key), [key], False))
    keys = list(run.items.keys())
    out.extend(replay(run, memo, inputs, ".keys", keys, True))
    out.append(("", list(run.items.finish())))
    return out
