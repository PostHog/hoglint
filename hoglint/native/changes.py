"""Select producer answers under a single snapshot, then publish the finished graph."""

from __future__ import annotations

import json
import zlib
import fcntl
import sqlite3
from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any, ClassVar

from hoglint.core.modules import ancestors
from hoglint.core.work import observations, verifying, zero_work
from hoglint.globs import glob_matches
from hoglint.ledger.cache import change_store
from hoglint.ledger.envelope import Envelope
from hoglint.ledger.listing import SOURCE_SUFFIXES, git, records
from hoglint.native.answer_store import (
    EXITS,
    Damage,
    Miss,
    Overlay,
    Reader,
    Sections,
    connect,
    corrupt,
    directory_digest,
    headroom,
    publish,
    quarantine,
    store_lock,
)
from hoglint.rules.rule_store import RuleImages


@dataclass(frozen=True)
class LinkInputs:
    repo: Path
    tree: str
    blobs: dict[str, str]
    links: set[str]
    roots: list[str]
    options: str
    database: str | None
    config_digest: str

    def identity(self) -> dict[str, Any]:
        """What an index keeps of the inputs it was linked under: a link under other inputs
        cannot patch it."""
        return {"options": self.options, "roots": self.roots, "config_digest": self.config_digest}


type ListingDelta = tuple[dict[str, bytes], list[str]]


@dataclass
class Capture:
    """What a link records into the change store, handed to `NativeAnalysis` by the two callers
    that record: a quick check's first run (`FocusedBuild`) and the quick check itself
    (`FocusedCapture`). A full check that only links from a stored root (`publish` off) passes
    one too. The link fills `inputs`; `work` collects what the caller reads back."""

    tree: str
    inputs: LinkInputs | None = None
    envelope: Envelope | None = None
    work: dict[str, Any] | None = None
    # Off for a full check that only links from a stored root (a quick check's hand-off): it
    # publishes nothing, and a run no root serves links cold without recording.
    publish: bool = True

    listing_delta: ListingDelta | None = None
    candidate_link: Any = None
    candidate_lock: ExitStack = field(default_factory=ExitStack)
    # The link whose stored candidates were opened, kept after they close: a section that fails
    # to decode unwinds as a panic, and only the link can say that it met store damage.
    damage_link: Any = None
    repair: bool = False
    invalidate: Callable[[], None] | None = None

    images: RuleImages | None = None
    # What the caller reads of the build of its own tree once the packs ran, before the build
    # releases its records: given a reader of the build and the link (a first run reads its pack
    # symbol inputs there, `FocusedBuild.read_symbols`).
    after_packs: Callable[[Any, Any], None] | None = None
    # What the caller does with the judged run before its report: given the run and its summary
    # (a first run publishes its root and builds the index there, `FocusedBuild.record`).
    after_run: Callable[[Any, Any], None] | None = None

    # Whether a link that fails from the stored root links cold in its place. The quick check's
    # capture runs a first run instead (`FocusedCapture`).
    cold_fallback: ClassVar[bool] = True

    def records(self, tree: str, stores: Any) -> bool:
        """Whether a build of `tree` records into the change store: only a build of the capture's
        own tree, with the store on."""
        return bool(tree) and self.tree == tree and stores.on("changes")

    def link_stored(
        self, native: Any, arguments: tuple[Any, ...], recover: bool, analyzed: list[str], partial_on: bool
    ) -> tuple[Any, tuple[int, int]]:
        """The link from the nearest stored root (`partial`). A first run links cold (tests of the
        change core turn `partial_on` on); a full check that only reads a root always tries one."""
        if self.publish and not partial_on:
            if self.work is not None:
                self.work["full_path"] = "cold"
            raise Miss("partial linking disabled")
        return partial(self, native, arguments, recover, analyzed, verifying.get())

    def evaluate[T](self, run: Callable[[], T]) -> T:
        """Discard the provisional evaluation if a late candidate is unreadable."""
        try:
            return run()
        except BaseException as error:
            damage = error if isinstance(error, Damage) else self.damage()
            if self.work is None or damage is None:
                raise
            # A late rule or summary read can fail after GraphSource
            # memoized the provisional graph. Discard both aliases.
            if self.invalidate is not None:
                self.invalidate()
                self.invalidate = None
            self.repair = True
            self.images = None
            self.work.clear()
            self.work.update(zero_work(), full_path="repair", fallback=str(damage))
        finally:
            self.close_candidates()
            self.damage_link = None
        return run()

    def linked_from_root(self) -> bool:
        """Whether the run linked only what changed since a stored root (`partial`), not cold."""
        return self.work is not None and self.work.get("full_path") == "candidates"

    def damage(self) -> Damage | None:
        """The store damage a failed read of a stored candidate met, or None when no read failed."""
        message = self.damage_link.candidate_damage() if self.damage_link is not None else None
        return Damage(message) if message else None

    def rule_base(self) -> tuple[str, str, list[str], list[str]] | None:
        if self.inputs is None or self.images is None:
            return None
        work = self.work or {}
        prefix = self.inputs.config_digest + "/" + (self.envelope.framework if self.envelope else "") + "/"
        parent = work.get("base") if "executed" in work and not work.get("fallback") else ""
        return (
            prefix + self.tree,
            prefix + parent if parent else "",
            work.get("executed", []),
            work.get("listed_modules", []),
        )

    def close_candidates(self) -> None:
        try:
            if self.candidate_link is not None:
                self.candidate_link.close_candidates()
        finally:
            self.candidate_link = None
            self.candidate_lock.close()


# The most changed Python sources a partial link takes from a stored root. Every changed source
# is in the selection, so a value above ROOT_SELECTION could never be reached; equal to it, a
# root too far away is dropped before any interface is computed.
ROOT_REACH: int = 400
# The most sources a partial link selects: the changed sources and every reader `follow` and
# `propagate` add. Each round links the whole selection, and real edits (a branch that merged
# master) take two rounds, so a few hundred selected files in, the partial link costs more than
# a cold one. The bound sits a little under that crossover: past it the loss grows with every
# file, while just under it the saving is close to nothing.
ROOT_SELECTION: int = 400


class NoRoot(Miss):
    """No stored root within reach: the run links cold, which is no failure."""


def root_key(snap: LinkInputs, env: Envelope, tree: str) -> str:
    return json.dumps(
        [tree, env.policy, env.engine, env.framework, snap.options, snap.roots, snap.config_digest],
        separators=(",", ":"),
    )


def base_tree(db: sqlite3.Connection, snap: LinkInputs, env: Envelope) -> str:
    def exists(tree: str) -> bool:
        return bool(db.execute("SELECT 1 FROM roots WHERE identity=?", (root_key(snap, env, tree),)).fetchone())

    head = git(snap.repo, "rev-parse", "HEAD^{tree}").strip()
    if head and exists(head):
        return head
    for tree in git(snap.repo, "log", "-n", "64", "--format=%T", "HEAD").splitlines():
        if exists(tree):
            return tree
    raise NoRoot("no compatible ancestor")


# A wide reader's posting sits in this many shard sections (`SHARDS` in binding/src/answers.rs).
POSTING_SHARDS = 16


def lookup(data: bytes | None) -> tuple[int, list[Any], list[bool]]:
    if data is None:
        return 0, [False, None, None, False, False], [False, False]
    count, binding, head = json.loads(data)
    return count, binding, head


def outside(pattern: str, module: str) -> bool:
    head, _, end = pattern.partition("*")
    return len(module) > len(head) + len(end) and module.startswith(head) and module.endswith(end)


SPECIAL = (
    ("<stars>", "stars"),
    ("<lazy>", "lazy"),
    ("__getattr__", "lazy"),
    ("<names>", "names"),
    ("<lines>", "lines"),
)


# The interface memo takes slots 0 to 1023. Late hints take the next LATE_SLOTS, one per namespace
# up to a collision: a first run's hints for partial links and the quick check's for its own
# then stay side by side, and a collision costs one unseeded late phase.
LATE_SLOT = 1024
LATE_SLOTS = 64


def late_slot(namespace: bytes) -> int:
    return LATE_SLOT + int.from_bytes(namespace[:2], "big") % LATE_SLOTS


def late_entry(namespace: bytes, paths: set[str]) -> tuple[int, bytes, bytes]:
    # Separate from answer identity. A hit grants no authority to reuse
    # a value. Even a stale seed reads only current inventory records.
    body = json.dumps(sorted(paths)[:512]).encode()
    return (late_slot(namespace), sha256(namespace + body).digest(), body)


def changed_blobs(repo: Path, base: str, tree: str) -> dict[str, tuple[str, str]]:
    """Each path that differs between two trees, with its blob in `base` and in `tree`: the null
    id where it is missing, and the same blob twice when only its mode changed."""
    fields = records(git(repo, "diff-tree", "-r", "-z", "--no-renames", base, tree))
    blobs: dict[str, tuple[str, str]] = {}
    # Each record is `:<mode> <mode> <blob> <blob> <status>`, then its path.
    for meta, path in zip(fields[::2], fields[1::2], strict=True):
        _, _, before, after, _ = meta.split(" ")
        blobs[path] = (before, after)
    return blobs


class Prediction:
    # Whether a listing change wakes the readers of the module names whose binding moved. The
    # quick check's prediction checks the counts only: its link round reads the commit's files
    # anyway.
    WAKES_READERS: ClassVar[bool] = True

    def __init__(self, reader: Reader, native: Any, snap: LinkInputs, parts: Sections):
        self.reader = reader
        self.snap = snap
        self.native = native
        self.parts = parts
        self.scan_names: set[str] = set()
        self.imports: set[str] = set()
        self.defer_listing = False
        # Set by `partial`: past this many changed sources, or this many selected ones, the root
        # is too far to link from.
        self.reach: int | None = None
        self.widest: int | None = None
        self.listing: set[str] = set()
        self.names: dict[str, str] = {}
        self.before: dict[str, dict[str, str]] = {}
        self.bits = {kind: 1 << i for i, kind in enumerate(native.TRACE_KINDS)}
        self.dirty: set[str] = set()
        self.pending: deque[str] = deque()
        self.postings: dict[str, tuple[list[str], list[tuple[int, str, list[int]]]]] = {}
        self.work: dict[str, Any] = {"prediction_facts": 0}
        self.cache: list[tuple[int, bytes, bytes]] = []
        self.namespace = b""

    def add(self, path: str) -> None:
        if path not in self.dirty:
            self.dirty.add(path)
            self.pending.append(path)

    def within_selection(self) -> None:
        """Raises NoRoot once the selection has grown past `widest`: the link would take every
        selected source in each round, which costs more than a cold link."""
        if self.widest is not None and len(self.dirty) > self.widest:
            raise NoRoot(f"the selection from the stored root is {len(self.dirty)} sources")

    def readers(self, module: str, selected: int | None = None) -> Iterator[tuple[str, str, int]]:
        if module not in self.postings:
            data = self.reader.get("read/" + module)
            posting = json.loads(data) if data else ([], [])
            if isinstance(posting, dict):
                paths, groups = [], []
                if posting != {"shards": POSTING_SHARDS}:
                    raise Damage("unknown posting layout")
                for i in range(POSTING_SHARDS):
                    shard = self.reader.get(f"shard/{i}/{module}")
                    if shard is None:
                        raise Damage("missing posting shard")
                    names, rows = json.loads(shard)
                    offset = len(paths)
                    groups.extend((kind, name, [offset + index for index in ids]) for kind, name, ids in rows)
                    paths.extend(names)
            else:
                paths, groups = posting
            self.postings[module] = (paths, groups)
        paths, groups = self.postings[module]
        for kind, name, indices in groups:
            if selected is None or kind & selected:
                for index in indices:
                    yield name, paths[index], kind

    def interfaces(
        self, old: dict[str, str], new: dict[str, str]
    ) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, str]]]:
        # A source may occur twice with different OIDs. Pair by request
        # position, checking the response path as well as cardinality.
        answers: tuple[dict[str, dict[str, str]], dict[str, dict[str, str]]] = ({}, {})
        missing = []
        for side, versions in enumerate((old, new)):
            for path, oid in versions.items():
                key = sha256(self.namespace + b"imports1" + json.dumps([path, oid]).encode()).digest()
                slot = int.from_bytes(key[:2], "big") % 1024
                hit = (
                    self.reader.db.execute("SELECT digest, body FROM interfaces WHERE slot=?", (slot,)).fetchone()
                    if self.namespace
                    else None
                )
                if hit and sha256(key + hit[1]).digest() == hit[0]:
                    keys, scan, imports = json.loads(zlib.decompress(hit[1]))
                    if side:
                        self.imports.update(imports)
                    self.scan_names.update(scan)
                    answers[side][path] = dict(keys)
                else:
                    missing.append((side, path, oid, key, slot))
        self.work["interface_hits"] = len(old) + len(new) - len(missing)
        self.work["prediction_facts"] += len(missing)
        if missing:
            blobs = [(path, oid, False) for _, path, oid, _, _ in missing]
            rows = self.native.blob_interfaces(str(self.snap.repo), blobs, self.snap.options, self.snap.database)
            for (side, path, _, key, slot), (actual, keys, scan, imports) in zip(missing, rows, strict=True):
                if actual != path:
                    raise Miss("wrong interface")
                self.scan_names.update(scan)
                answers[side][path] = dict(keys)
                if side:
                    self.imports.update(imports)
                if self.namespace:
                    body = zlib.compress(json.dumps((keys, scan, sorted(imports))).encode(), 1)
                    if len(body) <= 4096:
                        self.cache.append((slot, sha256(key + body).digest(), body))
        return answers

    def remember(self) -> None:
        # Keep the optional memo inside the main cap, below one
        # bounded set of slots. A collision costs a recomputation.
        db = self.reader.db
        db.rollback()
        if self.cache and headroom(db) > 16_000_000:
            try:
                with db:
                    db.executemany("INSERT OR REPLACE INTO interfaces VALUES(?,?,?)", self.cache)
            except sqlite3.DatabaseError as error:
                if corrupt(error):
                    raise

    def within_reach(self, changed: int) -> None:
        """Raises NoRoot when `changed` sources is past `reach`: every changed source is in the
        selection, so a root that far is too far to link from."""
        if self.reach is not None and changed > self.reach:
            raise NoRoot(f"the stored root is {changed} changed sources away")

    def blob_changes(self, paths: Iterable[str]) -> tuple[dict[str, str], dict[str, str]]:
        """The source files of `paths` whose blob differs from the root's: path -> the root's blob,
        and path -> this tree's blob, each only where that side holds the file."""
        old: dict[str, str] = {}
        new: dict[str, str] = {}
        for path in paths:
            if not path.endswith(SOURCE_SUFFIXES):
                continue
            previous = self.reader.get("blob/" + path)
            current = self.snap.blobs.get(path)
            if previous is not None and previous.decode() == current:
                continue
            if previous is not None:
                old[path] = previous.decode()
            if current is not None:
                new[path] = current
        return old, new

    def select(self, path: str, module: str) -> None:
        """Selects `path` and the other files of its module, which share its owners."""
        self.add(path)
        siblings = self.reader.get("owners/" + module)
        if siblings:
            for other in json.loads(siblings):
                self.add(other)

    def sources(self, base: str) -> None:
        snap = self.snap
        changed = changed_blobs(snap.repo, base, snap.tree)
        # A path whose blob changed to the blob this tree's sources hold is a changed source
        # whatever the root stored for it, so a far root is dropped before any stored read. The
        # count leaves out what only the stored blobs tell (a removed source, a link whose target
        # changed), so it never passes the exact count below.
        self.within_reach(
            sum(
                1
                for path, (base_blob, tree_blob) in changed.items()
                if path.endswith(SOURCE_SUFFIXES) and base_blob != tree_blob and snap.blobs.get(path) == tree_blob
            )
        )
        # A symlink can change contents without appearing in the diff.
        old, new = self.blob_changes(changed.keys() | snap.links)
        paths = sorted(old.keys() | new.keys())
        self.work["changed_sources"] = len(paths)
        self.within_reach(len(paths))
        if not paths:
            return
        names = dict(zip(paths, self.native.module_names(snap.roots, paths), strict=True))
        before, after = self.interfaces(old, new)
        listing = old.keys() ^ new.keys()
        self.domains(listing, names)
        self.follow(names, listing, before, after)

    def domains(self, listing: set[str], names: dict[str, str]) -> None:
        modules = {names[p] for p in listing}
        bits = self.bits
        # Used reads include star imports, which need no spelling of the requested name.
        for pattern, path, mask in self.readers("<domains>"):
            if listing and mask & bits["flag"] and pattern == "^every":
                raise Miss("global module enumeration")
            if (
                (mask & bits["used"] and pattern in self.scan_names)
                or (mask & bits["glob"] and any(glob_matches(pattern, p) for p in listing))
                or (mask & bits["outside"] and any(outside(pattern, m) for m in modules))
                or (mask & bits["flag"] and pattern == "^monkeypatch" and pattern in self.scan_names)
            ):
                self.add(path)

    def listing_delta(self) -> ListingDelta:
        # The envelope pins roots and external files. Only a listed
        # path can add/remove a blob or change its module's owner set.
        # Binding, namespace count and head status also depend on prefixes.
        keys = {"inventory"}
        for path in self.listing:
            name = self.names[path]
            keys.update(("blob/" + path, "owners/" + name, "lookup/" + name))
            keys.update("lookup/" + prefix for prefix in ancestors(name))
        updates = {}
        removed = []
        for key in keys:
            value = self.parts.get(key)
            if value is None:
                removed.append(key)
            else:
                updates[key] = value
        return updates, removed

    def membership(self, listing: set[str], names: dict[str, str], before: dict[str, dict[str, str]]) -> None:
        # Count paths, not distinct modules. A package, source and stub
        # can coexist. Only zero crossings affect namespace existence.
        delta: Counter[str] = Counter()
        for path in listing:
            module = names[path]
            if module:
                for key in [*ancestors(module), module]:
                    delta[key] += -1 if path in before else 1
        for key, change in delta.items():
            previous, old_binding, old_head = lookup(self.reader.get("lookup/" + key))
            current, new_binding, new_head = lookup(self.parts.get("lookup/" + key))
            if previous + change != current:
                raise Miss("inconsistent module listing")
            if not self.WAKES_READERS:
                continue
            changed = 0
            if old_binding != new_binding:
                changed |= self.bits["module"]
            if old_head != new_head:
                changed |= self.bits["head"]
            if changed:
                for _, owner, _ in self.readers(key, changed):
                    self.add(owner)

    def follow(
        self,
        names: dict[str, str],
        listing: set[str],
        before: dict[str, dict[str, str]],
        after: dict[str, dict[str, str]],
    ) -> None:
        bits = self.bits
        if self.defer_listing:
            self.listing, self.names, self.before = listing, names, before
        else:
            self.membership(listing, names, before)
        details = bits["alias"] | bits["class"] | bits["def"]
        bindings = bits["found"] | bits["missing"] | details
        for path, module in names.items():
            self.select(path, module)
            left, right = before.get(path, {}), after.get(path, {})
            moved = {name for name in left.keys() | right.keys() if left.get(name) != right.get(name)}
            special = 0
            for key, kind in SPECIAL:
                if key in moved:
                    special |= bits[kind]
            for name, owner, kind in self.readers(module):
                key = name.partition(".")[0]
                if (
                    path in listing
                    or kind & special
                    or (kind & bindings and key in moved)
                    or (kind & details and (not key or "<detail>" + key in moved))
                ):
                    self.add(owner)

    def propagate(self, limit: int | None = None) -> None:
        bits = self.bits
        while self.pending and limit != 0:
            if limit is not None:
                limit -= 1
            path = self.pending.popleft()
            previous = self.reader.get("writes/" + path)
            current = self.parts.get("writes/" + path)
            old, new = footprint(previous), footprint(current)
            for key in old.keys() | new.keys():
                if old.get(key) == new.get(key):
                    continue
                module, name, kind = key
                if kind == bits["flag"]:
                    raise Miss("global condition")
                for read_name, owner, _ in self.readers(module, kind):
                    if intersects(name, read_name):
                        self.add(owner)


def intersects(write: str, read: str) -> bool:
    # Empty means a module-wide probe. Computed stores use '*'.
    return write == read or write in {"", "*"} or read in {"", "*"}


def footprint(data: bytes | None) -> dict[tuple[str, str, int], str]:
    return {(m, n, k): digest for m, n, k, digest in json.loads(data or b"[]")}


def delta_overlay(
    db: sqlite3.Connection,
    identity: str,
    parent_digest: str | None,
    changed: str,
    link: Any,
    dirty: set[str],
    blobs: dict[str, str],
    listing_delta: ListingDelta | None,
    work: dict[str, Any],
    relist: bool | None = None,
) -> Overlay:
    """The root `identity` with the link's changes of `dirty` laid over it. It reads in one read
    transaction that first proves the root is the one the link started from (`parent_digest`), else
    raises `Miss(changed)`. With `relist` given, a link that relisted its sources must bring a
    listing delta, and one that did not must bring none. `work` takes how many producers it encoded
    before the overlay reads the stored pages, so a damaged one leaves the count."""
    db.execute("BEGIN")
    try:
        reader = Reader(db, identity)
        if directory_digest(reader) != parent_digest:
            raise Miss(changed)
        if relist is not None and relist != (listing_delta is not None):
            raise Miss("missing listing delta")
        parts, removed, work["encoded_producers"] = link.delta_parts(reader, dirty, blobs, listing_delta)
        return Overlay(reader, parts, removed)
    finally:
        db.rollback()


@dataclass(frozen=True)
class Observation:
    inputs: LinkInputs
    envelope: Envelope
    native: Any
    store: Path
    listing_delta: ListingDelta | None = None
    # The run met a damaged stored section (`Capture.repair`): the publication rebuilds the
    # directory instead of patching the parent's pages.
    damaged: bool = False

    def predict(self, db: sqlite3.Connection, parts: Sections) -> dict[str, Any]:
        db.execute("BEGIN")
        try:
            base = base_tree(db, self.inputs, self.envelope)
            reader = Reader(db, root_key(self.inputs, self.envelope, base))
            prediction = Prediction(reader, self.native, self.inputs, parts)
            prediction.sources(base)
            prediction.propagate()
            return dict(
                prediction.work,
                base=base,
                dirty=sorted(prediction.dirty),
                pages=len(reader.pages),
                read_bytes=reader.bytes_read,
                values_read=reader.values_read,
            )
        finally:
            db.rollback()

    def save(self, db: sqlite3.Connection, parts: Sections, rebuild: bool, stats: dict[str, Any] | None = None) -> int:
        identity = root_key(self.inputs, self.envelope, self.inputs.tree)
        checkout = str(self.inputs.repo.resolve())
        try:
            base = stats.get("base") if stats else None
            protected = root_key(self.inputs, self.envelope, base) if isinstance(base, str) else ""
            return publish(db, identity, parts, checkout, rebuild=rebuild, stats=stats, protected=protected)
        except (Damage, sqlite3.IntegrityError):
            return publish(db, identity, parts, checkout, rebuild=True, stats=stats)

    def predict_and_publish(self, parts: Sections, work: dict[str, Any], hints: list[str]) -> None:
        with connect(self.store) as db:
            rebuild = self.damaged
            try:
                if observations.get() is not None:
                    work.update(self.predict(db, parts))
                else:
                    work["base"] = base_tree(db, self.inputs, self.envelope)
            except EXITS:
                raise
            except BaseException as error:
                if isinstance(error, sqlite3.DatabaseError) and corrupt(error):
                    raise
                work["full"] = str(error)
                rebuild = rebuild or isinstance(error, Damage)
            try:
                work["objects_written"] = self.save(db, parts, rebuild, work)
                if hints and headroom(db) > 16_000_000:
                    namespace = sha256(root_key(self.inputs, self.envelope, "").encode()).digest()
                    with db:
                        db.execute("INSERT OR REPLACE INTO interfaces VALUES(?,?,?)", late_entry(namespace, set(hints)))
            except (Miss, sqlite3.DatabaseError, OSError) as error:
                if isinstance(error, sqlite3.DatabaseError) and corrupt(error):
                    raise
                work["publish_error"] = str(error)

    def incremental(self, link: Any, work: dict[str, Any], oracle: bool) -> None:
        snap = self.inputs
        identity = root_key(snap, self.envelope, work["base"])
        with connect(self.store) as db:
            dirty = set(work["executed"])
            blobs = {p: snap.blobs[p] for p in dirty if p in snap.blobs}
            parts = delta_overlay(
                db,
                identity,
                work["parent_digest"],
                "link parent changed",
                link,
                dirty,
                blobs,
                self.listing_delta,
                work,
                relist=work["relist"],
            )
            work["patched_pages"] = len(parts.pages)
            if oracle:
                work["same_root"] = sha256(parts.directory).hexdigest() == work["cold_root"]
                if not work["same_root"]:
                    raise Miss("directory differs from cold encode")
            work["objects_written"] = publish(
                db,
                root_key(snap, self.envelope, snap.tree),
                parts,
                str(snap.repo.resolve()),
                protected=identity,
                stats=work,
            )

    def observe(self, link: Any, work: dict[str, Any], oracle: bool) -> None:
        if "executed" in work and "fallback" not in work:
            try:
                work["candidate_count"], work["candidate_reads"], work["candidate_owners"], work["candidate_bytes"] = (
                    link.candidate_counts()
                )
                self.incremental(link, work, oracle)
                return
            except (Miss, sqlite3.DatabaseError, OSError, ValueError) as error:
                if isinstance(error, sqlite3.DatabaseError) and corrupt(error):
                    quarantine(self.store)
                work["delta_error"] = str(error)
                # Reused writers have no full read trace in this link.
                # Preserve the coherent parent on a failed delta.
                if not oracle:
                    return
        parts = link.answer_parts(self.inputs.roots, self.inputs.blobs, oracle)
        if observations.get() is not None:
            work["trace_sorts"] = link.trace_sorts()
            work["posting_lookups"], work["posting_rows"] = parts.posting_counts
        if oracle:
            work["truth"] = parts.truth
        try:
            self.predict_and_publish(parts, work, link.late_seed())
        except sqlite3.DatabaseError as error:
            if not corrupt(error):
                raise
            quarantine(self.store)
            self.predict_and_publish(parts, work, link.late_seed())
            work["full"] = "corrupt database"


class WriterInputs:
    """The directory proves absence. A positive bucket must still have a
    matching contribution from a writer outside the current frontier."""

    def __init__(self, reader: Reader, work: dict[str, Any]) -> None:
        self.reader = reader
        self.work = work
        self.loaded: dict[str, bytes] = {}
        self.probed: set[str] = set()
        self.questions: set[tuple[str, str]] = set()
        work.update(input_records=0, input_bytes=0, input_probes=0, input_absent=0, flag_records=0)

    def seed(self, prediction: Prediction, prior: set[tuple[str, str]]) -> None:
        # A newly imported class can cause several previously unseen
        # operations. A single positive would discard the entire trial.
        # Probe only changed modules, their imports and prior questions.
        modules = set(prediction.names.values()) | prediction.imports
        modules.update(key.split("/", 2)[2] for key, _ in prior if key.startswith("give/"))
        keys = {
            (f"give/{kind}/{module}", "")
            for module in modules
            for kind in ("class-stored", "read-class", "touched", "touched-module", "based", "memo", "loader", "stored")
        }
        keys.update((f"give/touched-module/{prefix}", "") for module in modules for prefix in ancestors(module))
        positive = self.fetch(keys)
        self.questions.update(prediction.native.Sections.input_names(positive))
        self.work["seeded_inputs"] = len(positive)

    def fetch(self, questions: set[tuple[str, str]]) -> dict[str, bytes]:
        keys = {k for k, _ in questions}
        self.questions.update(questions)
        for k in sorted(keys - self.probed):
            body = self.reader.get(k)
            if body is None:
                if k == "flags":
                    raise Miss("missing global flags")
                self.work["input_absent"] += 1
            else:
                self.loaded[k] = body
                self.work["input_bytes"] += len(body)
                if k == "flags":
                    self.work.update(flag_records=1, flag_bytes=len(body))
        self.probed.update(keys)
        self.work["input_probes"] = len(self.probed)
        self.work["input_records"] = len(self.loaded)
        return {key: self.loaded[key] for key in keys if key in self.loaded}


def open_candidates(active: Capture, reader: Reader, link: Any, work: dict[str, Any]) -> None:
    path = change_store()
    active.candidate_lock.enter_context(store_lock(path, fcntl.LOCK_SH))
    try:
        link.open_candidates(str(path), reader.directory)
    except ValueError as error:
        raise Damage(f"candidate section unavailable: {error}") from error
    active.damage_link = link
    work["column_files"], work["column_bytes"], work["column_expanded"], _, _ = link.consumer_reads()
    work["projected_columns"] = work["column_files"]


def finish_late(link: Any, prediction: Prediction, reader: Reader, work: dict[str, Any], seed: bool) -> None:
    hints: set[str] = set()
    if seed:
        row = reader.db.execute(
            "SELECT digest,body FROM interfaces WHERE slot=?", (late_slot(prediction.namespace),)
        ).fetchone()
        if row and sha256(prediction.namespace + row[1]).digest() == row[0]:
            hints = set(json.loads(row[1]))
            work["late_hints"] = link.seed_late(hints)
    participants = reader.get("participants")
    if participants is None:
        raise Miss("missing late participants")
    work["late_facts"] = link.finish_selected(participants)
    if extra_paths := link.late_seed():
        prediction.cache.append(late_entry(prediction.namespace, hints.union(extra_paths)))
    work["participant_bytes"] = len(participants)


# Writer-input retries inside one link round.
MAX_DISCARDED = 8


def link_round(
    native: Any,
    arguments: tuple[Any, ...],
    recover: bool,
    inputs: WriterInputs,
    used: bytes | None,
    seeds: dict[str, bytes],
    prefetch: set[str],
    late: bytes | None,
    layout: bytes | None,
    selection: set[str],
    work: dict[str, Any],
) -> tuple[Any, list[str], list[list[str]]]:
    """One link of `selection`, retried while a writer input it asked for changes the answer.
    Returns the link, what its last attempt fetched, and the inputs each discarded attempt
    fetched."""
    discarded: list[list[str]] = []
    while True:
        link = native.link_blobs(
            *arguments,
            recover=recover,
            stored=inputs.loaded,
            used=used,
            seeds=seeds,
            prefetch=sorted(prefetch),
            late=late,
            layout=layout,
            dirty=selection,
            questions=inputs.questions,
        )[0]
        files, reads, names = link.link_counts()
        work["link_names"] = work.get("link_names", 0) + names
        work["link_files"] = work.get("link_files", 0) + files
        work["link_fact_reads"] = work.get("link_fact_reads", 0) + reads
        fetched = link.fetched()
        prefetch.update(fetched)
        # The first diverging decision must have asked its key.
        # A new negative therefore never discards an attempt.
        missing = link.questions(selection) - inputs.questions
        extra = inputs.fetch(missing)
        if not extra or not native.Sections.contributes(extra, missing, selection):
            return link, fetched, discarded
        discarded.append(sorted(extra))
        if len(discarded) >= MAX_DISCARDED:
            raise Miss("writer input propagation limit")


def partial(
    active: Capture,
    native: Any,
    arguments: tuple[Any, ...],
    recover: bool,
    analyzed: list[str],
    oracle: bool,
) -> tuple[Any, tuple[int, int]]:
    """New writes can add readers. Discard the provisional graph and
    replay from the same immutable root until every such reader ran."""
    if active.repair:
        raise Miss((active.work or {})["fallback"])
    snap, work, env = active.inputs, active.work, active.envelope
    if snap is None or env is None or work is None or not env.inputs:
        raise Miss("missing live envelope")
    with connect(change_store()) as db:
        db.execute("BEGIN")
        base = base_tree(db, snap, env)
        reader = Reader(db, root_key(snap, env, base))
        prediction = Prediction(reader, native, snap, native.Sections({}))
        prediction.namespace = sha256(root_key(snap, env, "").encode()).digest()
        prediction.defer_listing = True
        prediction.reach = ROOT_REACH
        prediction.widest = ROOT_SELECTION
        prediction.sources(base)
        prediction.within_selection()
        work["selection_values"] = reader.values_read
        work["selection_bytes"] = reader.bytes_read
        relist = bool(prediction.listing)
        work["listed_modules"] = sorted({prediction.names[path] for path in prediction.listing})
        used = reader.get("used")
        late = None if prediction.work["changed_sources"] else reader.get("late")
        work["late_hit"] = late is not None
        layout = None if relist else reader.get("layout")
        work["layout_records"] = int(layout is not None)
        work["layout_bytes"] = len(layout or b"")
        inputs = WriterInputs(reader, work)
        rounds = 0
        # Refresh statuses for changed inputs even outside analyzed scopes.
        prefetch = set(prediction.names)
        work["late_hints"] = 0
        while True:
            rounds += 1
            if rounds > 8:
                raise Miss("write propagation limit")
            selection = prediction.dirty.copy()
            seeds = {path: body for path in selection if (body := reader.get("answer/" + path)) is not None}
            prior = native.Sections.prior_questions(seeds)
            if rounds == 1 and len(prediction.names) >= 32:
                inputs.seed(prediction, prior)
            inputs.fetch(prior)
            link, fetched, discarded = link_round(
                native, arguments, recover, inputs, used, seeds, prefetch, late, layout, selection, work
            )
            work.setdefault("input_queries", []).append(len(inputs.questions))
            work.setdefault("fetched", []).append(fetched)
            attempts = 1 + len(discarded)
            work["selected_ops"] = work.get("selected_ops", 0) + link.selected_ops()
            work.setdefault("attempts_per_round", []).append(attempts)
            work.setdefault("discarded_trials", []).append(discarded)
            work["fact_rounds"] = work.get("fact_rounds", 0) + attempts
            work["producers_run"] = work.get("producers_run", 0) + attempts * len(selection.intersection(analyzed))
            # A newly dirty producer can change an already executed
            # producer's output too. Revisit all selected writes each round.
            prediction.pending = deque(sorted(selection))
            prediction.parts = link.change_parts(snap.roots, snap.blobs if prediction.listing else {}, selection)
            if prediction.listing:
                active.listing_delta = prediction.listing_delta()
                work["listing_rebuilds"] = work.get("listing_rebuilds", 0) + 1
                work["listing_updates"] = sum(map(len, active.listing_delta))
                prediction.membership(prediction.listing, prediction.names, prediction.before)
                prediction.listing = set()
            prediction.propagate(len(selection))
            prediction.within_selection()
            if prediction.dirty == selection:
                break
        work.update(
            clean_read_bytes=reader.bytes_read, producer_values=reader.values_read, producer_pages=len(reader.pages)
        )
        finish_late(link, prediction, reader, work, late is None)
        stored = [path for path in analyzed if path not in selection]
        headers = reader.get("headers")
        if headers is None:
            raise Miss("missing file metadata")
        work["header_bytes"] = len(headers)
        result = (link, link.install_inputs(headers))
        work["view_pages"], work["view_bytes"] = link.install_views(reader, selection)
        work["binding_lists"], work["coverage_hash_entries"], work["coverage_postings"] = link.view_counts()
        work["query_bytes"] = link.patch_queries(reader, selection)
        work["view_writes"], work["view_write_bytes"], work["query_writes"], work["query_write_bytes"] = (
            link.changed_views()
        )
        traces = {path: reader.get("answer/" + path) for path in stored} if oracle else None
        work.update(
            prediction.work,
            base=base,
            dirty=sorted(selection),
            relist=relist,
            parent_digest=directory_digest(reader),
            pages=len(reader.pages),
            values_read=reader.values_read,
            read_bytes=reader.bytes_read,
        )
        work.update(rounds=rounds, reused=len(stored), executed=sorted(selection))
        # A reader (a hand-off) publishes nothing, so it writes nothing: its interface rows and
        # late hints would take bounded slots that the quick check's memo uses.
        if active.publish:
            prediction.remember()
        else:
            db.rollback()
    # Python and the native extension may use separate SQLite builds.
    # Hand over the immutable page hashes only after Python has closed
    # its connection. End the native read before publishing in Python.
    active.candidate_link = link
    open_candidates(active, reader, link, work)
    if oracle:
        work["reused_layout"] = link.scope_plan()[0]
        link.verify_traces(traces)
        reference = native.link_blobs(*arguments, recover=recover)
        differences = link.graph_differences(reference[0])
        cold = reference[0].answer_parts(snap.roots, snap.blobs, True)
        work["truth"] = cold.truth
        work["cold_root"] = sha256(cold.directory).hexdigest()
        work["graph_differences"] = differences
        if differences:
            work["fallback"] = "graph mismatch"
            return reference
    work["full_path"] = "candidates"
    return result
