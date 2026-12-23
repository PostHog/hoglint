"""Pack steps as items, and the reads each item makes.

A pack step may run as items: one per file, say, plus folds over the whole repo. Each item runs
inside a frame of the tracer, and every read the pack reader answers while it runs is noted in
that frame: a question (a kind and a key) and a digest of its answer, "not found" included. A
memo that items share (`TracedMemo`) gives each item that takes an entry the reads the entry was
computed from. So an item's reads are everything its output depends on: when every answer is the
same in another snapshot, the item would ask the same questions in the same order and make the
same output.

A file's facts are read so often that a frame notes the file alone (`Frame.files`); the answer is
the file's content key, which the store looks up when it writes the item.

With a store (hoglint/native/memo_store.py), each item is kept with its reads and output, and a
later run takes the stored output when every read has the same answer again (`Tracer.current`):
the reader answers its own reads again, a fold answers the reads of its state. Each kind of read
is declared once (`TracedQuery`, `TracedMap`, `PerFileRead`), so its note and its answer again
build the same form.

The tracer belongs to the run's pack memo, and the pack reader hands it out (`reader.tracer`).
With no memo it is a `NullTracer`, which notes and answers nothing. With no frame open, a read
costs one check.
"""

from __future__ import annotations

import sys
import time
import zlib
import hashlib
import weakref
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from types import MethodType
from typing import TYPE_CHECKING, Any, Protocol, cast

if TYPE_CHECKING:
    from hoglint.core.subscriptions import Inputs

import orjson

from hoglint.core.work import begin_item, count, pack_work, reused_items
from hoglint.model import LANGUAGE_PYTHON, Context, Edge, EntityId, Resolution, Site
from hoglint.plugins import Note, Refinement, Refinements

Output = Edge | Refinement | Refinements
# What a step makes: outputs, and the notes only a step's run or its items' `finish` record;
# a stored item holds outputs only.
Made = Output | Note
Read = tuple[str, str]

# The read of a file's facts, noted by file id; its answer is the file's content key.
FILE = "file"
# Test only: reads of these kinds (comma-separated, or "*" for every kind) are left out of every
# stored item, so a replay must find the miss.
DROP_ENV = "HOGLINT_PACK_MEMO_DROP"
DIGEST_BYTES = 12
ALL_KINDS = "*"
# A step's stored state is split by item key into this many parts.
PARTS = 64
ZLIB_LEVEL = 1


# Longer answer texts (a listing, a whole map) rarely repeat and would only fill the cache.
SHORT_TEXT = 256


@lru_cache(maxsize=1 << 16)
def short_digest(text: str) -> str:
    """Short answers repeat (None, a label, an empty list), so their digest is kept."""
    return hashlib.blake2b(text.encode(), digest_size=DIGEST_BYTES).hexdigest()


def text_digest(text: str) -> str:
    if len(text) <= SHORT_TEXT:
        return short_digest(text)
    return hashlib.blake2b(text.encode(), digest_size=DIGEST_BYTES).hexdigest()


def digest(answer: object) -> str:
    """A digest of an answer's `repr`. Callers pass answers whose repr does not depend on the hash
    seed: no sets, or sets made sorted lists first."""
    return text_digest(repr(answer))


def key_of(*parts: object) -> str:
    """A read's key from its parts, as a JSON list: `parts_of` reads it back."""
    return orjson.dumps(parts).decode()


def parts_of(key: str) -> list[Any]:
    return orjson.loads(key)


def edge_form(edge: Edge) -> tuple[object, ...]:
    """An edge as an answer: every field but its run-local handle, contexts sorted."""
    return (
        edge.kind,
        edge.site,
        edge.surface,
        edge.targets,
        edge.resolution.value,
        sorted(edge.contexts),
        edge.producer,
        edge.via,
        edge.use,
        edge.shape,
        edge.shape_detail,
        edge.attrs,
    )


@dataclass(frozen=False, slots=True)
class Frame:
    """The reads of one item, or of one memo entry: questions with digested answers, and the ids
    of the files whose facts it read."""

    reads: set[Read] = field(default_factory=set)
    files: set[int] = field(default_factory=set)
    step: str = ""  # the step a step's own frame runs
    keep: bool = True  # a step's own frame keeps no read: no one reads them

    def add(self, other: Frame) -> None:
        self.reads |= other.reads
        self.files |= other.files


class FileKeys(Protocol):
    """A snapshot's files by id: the path, and the content key a file read is answered by (None
    for a file read from no stable content, which no stored read can match)."""

    def path(self, file: int) -> str: ...

    def key(self, path: str) -> str | None: ...


class FileKeysMap:
    """`FileKeys` over a list of paths and a map of content keys by path."""

    def __init__(self, paths: list[str], keys: dict[str, str | None]) -> None:
        self.paths = paths
        self.keys = keys
        self.excluded: list[str] = []
        self.modules: dict[str, str] = {}
        self.heads: list[str] = []
        self.import_spellings: Callable[[list[str]], set[str]] | None = None

    def path(self, file: int) -> str:
        return self.paths[file]

    def key(self, path: str) -> str | None:
        return self.keys.get(path)


class DigestMap:
    """A verifier that answers reads again from a digest per key, `default` for a key it lacks:
    a part checks these with no call per read."""

    def __init__(self, digests: dict[str, str], default: str) -> None:
        self.digests = digests
        self.default = default

    def __call__(self, key: str) -> str:
        return self.digests.get(key, self.default)


class Tracer:
    """Notes what the running item reads. `answers` keeps the digest of each answer, once per run:
    an answer does not change while the packs run, except an edge query's, whose key names the
    step it ran in.

    `verifiers` answer a read again in this run, as a digest, so a stored item is checked: the
    reader registers its kinds, a pack the kinds of the state it folds. A read of a kind no one
    answers does not hold."""

    def __init__(self, *, subscriptions: bool = False) -> None:
        self.subscriptions = subscriptions
        self.frames: list[Frame] = []
        self.answers: dict[Read, str] = {}
        self.verifiers: dict[str, Callable[[str], str | None]] = {}
        self.files: FileKeys | None = None
        self.inventory: set[str] = set()
        self.public: dict[str, str] = {}
        self.prefetch: Callable[[set[str]], None] | None = None
        self.dependencies: Callable[[list[Read]], list[list[str]]] | None = None

    def publish(self, kinds: Iterable[str], data: Callable[[], object]) -> None:
        if self.subscriptions and self.files is not None:
            value = digest(data())
            self.public.update(dict.fromkeys(kinds, value))

    @property
    def step_name(self) -> str:
        """The running step, which an edge query's key names."""
        return self.frames[0].step if self.frames else ""

    def keeps(self) -> bool:
        """Whether the running frame keeps its reads: an item's or a memo entry's, not a step's."""
        return bool(self.frames) and self.frames[-1].keep

    def answer_with(self, kind: str, answer: Callable[[str], object]) -> None:
        """Answers reads of `kind` again by `answer(key)`, the same answer its note digests."""
        self.verifiers[kind] = lambda key: digest(answer(key))

    def verify_by_map(self, kind: str, values: Mapping[str, Any], form: Callable[[Any], object], empty: object) -> None:
        """Answers reads of `kind` again from a digest of `form(value)` per key, of `form(empty)`
        for a key `values` lacks: what a part checks without a call per read."""
        digests = {key: digest(form(value)) for key, value in values.items()}
        self.verifiers[kind] = DigestMap(digests, digest(form(empty)))

    def maps(self) -> dict[str, DigestMap]:
        """The kinds answered again from a digest per key."""
        return {kind: found for kind, found in self.verifiers.items() if isinstance(found, DigestMap)}

    def current(self, kind: str, key: str) -> str | None:
        """The digest of a read's answer in this run; None when no one can answer it."""
        read = (kind, key)
        found = self.answers.get(read)
        if found is not None:
            return found
        if kind == FILE:
            return self.files.key(key) if self.files is not None else None
        verifier = self.verifiers.get(kind)
        if verifier is None:
            return None
        try:
            found = verifier(key)
        except Exception:  # noqa: BLE001 - a read that cannot be answered again does not hold
            return None
        if found is not None:
            self.answers[read] = found
        return found

    def stored_reads(self, frame: Frame) -> list[list[str]] | None:
        """A frame's reads as (kind, key, digest), files by path and content key; None when one
        has no digest, so the item is not stored."""
        out: list[list[str]] = []
        for kind, key in frame.reads:
            found = self.answers.get((kind, key))
            if found is None:
                return None
            out.append([kind, key, found])
        if frame.files and self.files is None:
            return None
        for file in frame.files:
            assert self.files is not None
            path = self.files.path(file)
            content = self.files.key(path)
            if content is None:
                return None
            out.append([FILE, path, content])
        return out

    def note(self, kind: str, key: str, value: object, form: Callable[[Any], object] | None = None) -> None:
        """A read whose answer is `form(value)`, or `value` with no form: the answer is built and
        digested only the first time the run notes the read. A step's frame keeps no read, but its
        answer still serves a later check of a read no one can answer again (an edge query)."""
        if not self.frames:
            return
        read = (kind, key)
        frame = self.frames[-1]
        if frame.keep:
            frame.reads.add(read)
        if read not in self.answers:
            self.answers[read] = digest(value if form is None else form(value))

    def note_file(self, file: int) -> None:
        if self.keeps():
            self.frames[-1].files.add(file)

    def merge(self, frame: Frame) -> None:
        if self.keeps():
            self.frames[-1].add(frame)

    @contextmanager
    def frame(self) -> Iterator[Frame]:
        """A frame for one item or memo entry; its reads also count for the frame around it."""
        frame = Frame()
        self.frames.append(frame)
        try:
            yield frame
        finally:
            self.frames.pop()
            self.merge(frame)

    @contextmanager
    def step(self, name: str) -> Iterator[None]:
        """The frame of one step, around its items: it names the step for edge queries."""
        self.frames.append(Frame(step=name, keep=False))
        try:
            yield
        finally:
            self.frames.pop()


class NullTracer(Tracer):
    """The tracer of a run with no pack memo: it opens no frame, so it notes nothing, and it
    keeps no answer."""

    def answer_with(self, kind: str, answer: Callable[[str], object]) -> None:
        return None

    def verify_by_map(self, kind: str, values: Mapping[str, Any], form: Callable[[Any], object], empty: object) -> None:
        return None

    def current(self, kind: str, key: str) -> str | None:
        return None

    @contextmanager
    def frame(self) -> Iterator[Frame]:
        yield Frame()

    @contextmanager
    def step(self, name: str) -> Iterator[None]:
        yield


# Never changes: it holds no frame and no answer.
NULL_TRACER = NullTracer()


class TracedMemo[K, V]:
    """A memo that items share. An entry keeps the reads it was computed from, and an item that
    takes the entry gets those reads too, so the memo hides no read."""

    def __init__(self, tracer: Tracer) -> None:
        self.tracer = tracer
        self.entries: dict[K, tuple[V, Frame | None]] = {}

    def get(self, key: K, compute: Callable[[], V]) -> V:
        found = self.entries.get(key)
        # An entry computed outside any frame has no reads to hand on, so a frame computes it again.
        if found is not None and (found[1] is not None or not self.tracer.frames):
            value, reads = found
            if reads is not None:
                self.tracer.merge(reads)
            return value
        if not self.tracer.frames:
            value = compute()
            self.entries[key] = (value, None)
            return value
        with self.tracer.frame() as reads:
            value = compute()
        self.entries[key] = (value, reads)
        return value


class Traced(Protocol):
    """A declared read the tracer answers again: a `TracedQuery` or a `TracedMap`."""

    tracer: Tracer

    def answer_reads(self) -> None: ...


class OwnerMethod:
    """A bound method held weakly, so a traced query or a memo that is an attribute of the method's
    owner makes no reference cycle (a native run frees no cycle: `batch_mode`)."""

    __slots__ = ("method", "name")

    def __init__(self, method: MethodType) -> None:
        self.method = weakref.WeakMethod(method)
        self.name = method.__qualname__

    def __call__(self, *args: Any) -> Any:
        method = self.method()
        if method is None:
            raise ReferenceError(f"{self.name} was called after its owner was freed")
        return method(*args)


def held[F: Callable[..., Any]](function: F) -> F:
    """`function`, or a bound method held weakly by its owner's query."""
    if not isinstance(function, MethodType):
        return function
    return cast(F, OwnerMethod(function))


class TracedQuery:
    """One kind of read, declared once: `ask(*parts)` gives a question's value, and `form(value)`
    is the answer its read is noted and checked by (the value itself with no form). The read's key
    is `key_of(*parts)`, or with `plain` its one string part. Calling the query asks and notes;
    `answer_reads` lets the tracer answer its reads again from their keys, by the same ask and form.
    """

    def __init__(
        self,
        tracer: Tracer,
        kind: str,
        ask: Callable[..., Any],
        form: Callable[[Any], object] | None = None,
        plain: bool = False,
    ) -> None:
        self.tracer = tracer
        self.kind = kind
        # A query is an attribute of its owner and is called through it: the owner is alive when it runs.
        self.ask = held(ask)
        self.form = form if form is None else held(form)
        self.plain = plain

    def key(self, parts: tuple[Any, ...]) -> str:
        return parts[0] if self.plain else key_of(*parts)

    def answer(self, parts: tuple[Any, ...]) -> object:
        value = self.ask(*parts)
        return value if self.form is None else self.form(value)

    def again(self, key: str) -> object:
        return self.answer((key,) if self.plain else tuple(parts_of(key)))

    def __call__(self, *parts: Any) -> Any:
        found = self.ask(*parts)
        if self.tracer.frames:
            self.tracer.note(self.kind, self.key(parts), found, self.form)
        return found

    def note(self, *parts: Any) -> None:
        """A read whose value the caller has another way: its answer is asked only the first
        time the run notes it."""
        if self.tracer.frames:
            self.tracer.note(self.kind, self.key(parts), parts, self.answer)

    def answer_reads(self) -> None:
        self.tracer.answer_with(self.kind, self.again)


class TracedMap[K, V](dict[K, V]):
    """A map whose lookups are reads of `kind`. A key's read is keyed by `key(k)` (by the key
    itself with no `key`: a map keyed by strings) and answered by `form(value)`, None for an
    absent key. Every way to read the whole map (a walk, `keys`, `values`, `items`, `len`) is one
    read of `*`, answered by every entry in order. Its reads are answered again from the map as it
    is then, so a map registers (`answer_reads`) once it is complete."""

    __slots__ = ("by_key", "form", "key", "kind", "tracer")

    def __init__(
        self,
        tracer: Tracer,
        kind: str,
        entries: Mapping[K, V],
        key: Callable[[K], str] | None = None,
        form: Callable[[V], object] | None = None,
    ) -> None:
        super().__init__(entries)
        self.tracer = tracer
        self.kind = kind
        self.key = key
        self.form = form
        self.by_key: dict[str, K] | None = None

    def answer(self, value: V | None) -> object:
        if value is None or self.form is None:
            return value
        return self.form(value)

    def whole(self, _: object = None) -> list[tuple[object, object]]:
        """The answer of the whole map's read."""
        key = self.key
        return [(k if key is None else key(k), self.answer(v)) for k, v in dict.items(self)]

    def again(self, key: str) -> object:
        if key == "*":
            return self.whole()
        if self.key is None:
            return self.answer(dict.get(self, key))  # type: ignore[call-overload]
        if self.by_key is None:
            self.by_key = {self.key(k): k for k in dict.keys(self)}
        found = self.by_key.get(key)
        return None if found is None else self.answer(dict.__getitem__(self, found))

    def answer_reads(self) -> None:
        self.tracer.answer_with(self.kind, self.again)

    def note(self, key: K, found: V | None) -> None:
        read = key if self.key is None else self.key(key)
        # A map keyed by strings answers None to any other key, whatever the snapshot.
        if isinstance(read, str):
            self.tracer.note(self.kind, read, found, self.answer)

    def note_all(self) -> None:
        if self.tracer.frames:
            self.tracer.note(self.kind, "*", None, self.whole)

    def get(self, key: K, default: Any = None) -> Any:  # type: ignore[override]  # ty: ignore[invalid-method-override]
        found = dict.get(self, key)
        if self.tracer.frames:
            self.note(key, found)
        return default if found is None else found

    def __getitem__(self, key: K) -> V:
        if self.tracer.frames:
            self.note(key, dict.get(self, key))
        return dict.__getitem__(self, key)

    def __contains__(self, key: object) -> bool:
        return self.get(cast(K, key)) is not None

    def __iter__(self) -> Iterator[K]:
        self.note_all()
        return dict.__iter__(self)

    def __len__(self) -> int:
        self.note_all()
        return dict.__len__(self)

    def keys(self) -> Any:
        self.note_all()
        return dict.keys(self)

    def values(self) -> Any:
        self.note_all()
        return dict.values(self)

    def items(self) -> Any:
        self.note_all()
        return dict.items(self)


class PerFileRead[V]:
    """A read of one file's part of a value asked of the whole snapshot once (say, the defs a
    `decorate` edge marks, by file): keyed by the file's path, answered by `form(value)`, by
    `form(empty)` for a file with no part. The step answers it again from a digest per file."""

    def __init__(self, tracer: Tracer, kind: str, values: dict[str, V], form: Callable[[V], object], empty: V) -> None:
        self.tracer = tracer
        self.kind = kind
        self.values = values
        self.form = form
        self.empty = empty
        tracer.verify_by_map(kind, values, form, empty)

    def read(self, path: str) -> V:
        """The part of one file, a read of the item that runs it."""
        value = self.values.get(path, self.empty)
        self.tracer.note(self.kind, path, value, self.form)
        return value


@dataclass(frozen=True, slots=True)
class ItemOutput:
    """What one item makes: edges and refinements in order, and data the step keeps (`take`)."""

    outputs: list[Output]
    data: Any = None


# The output of most items: no edge and no data, shared so a reused item makes no object.
NOTHING = ItemOutput([])


class StepItems(Protocol):
    """A step's items. `folds` run one after another, each item's data taken before the next one
    runs, so a later item may read what an earlier one built. The items of `keys` read no other
    item of the step: they run after the folds, `prepare` first gets the keys that will run, and
    their data is taken in key order. A step's output is the folds' outputs, then the keys'
    outputs, then `finish`."""

    def folds(self) -> Sequence[str]: ...

    def keys(self) -> Sequence[str]: ...

    def prepare(self, keys: Sequence[str]) -> None: ...

    def run_item(self, key: str) -> ItemOutput: ...

    def take(self, key: str, data: Any) -> None: ...

    def finish(self) -> Iterable[Made]: ...


class Items:
    """A base for `StepItems`: no folds, nothing to prepare, take or finish."""

    def folds(self) -> Sequence[str]:
        return ()

    def keys(self) -> Sequence[str]:
        return ()

    def prepare(self, keys: Sequence[str]) -> None:
        return None

    def run_item(self, key: str) -> ItemOutput:
        raise NotImplementedError

    def take(self, key: str, data: Any) -> None:
        return None

    def finish(self) -> Iterable[Made]:
        return ()


MODE_ENV = "HOGLINT_PACK_MEMO"
STATS_ENV = "HOGLINT_PACK_MEMO_STATS"
OFF = "off"
TRACE = "trace"


@dataclass(frozen=False, slots=True)
class StepStats:
    """What one step's items did, for `HOGLINT_PACK_MEMO_STATS`: the items that ran and their
    read counts, the items reused, and the seconds spent running and checking items."""

    name: str
    reads: list[int] = field(default_factory=list)
    files: list[int] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)
    reused: int = 0
    run_wall: float = 0.0
    run_cpu: float = 0.0
    check_wall: float = 0.0
    check_cpu: float = 0.0
    changed: dict[str, int] = field(default_factory=dict)  # read kind -> stored reads whose answer changed
    seen_changed: set[Read] = field(default_factory=set)  # a read held by several parts counts once

    def timed[T](self, check: bool, work: Callable[[], T]) -> T:
        """`work()`, its seconds added to the items' run time, or with `check` to their check time."""
        wall, cpu = time.perf_counter(), time.process_time()
        found = work()
        wall, cpu = time.perf_counter() - wall, time.process_time() - cpu
        if check:
            self.check_wall += wall
            self.check_cpu += cpu
        else:
            self.run_wall += wall
            self.run_cpu += cpu
        return found

    def count_changed(self, kind: str, key: str) -> None:
        if (kind, key) in self.seen_changed:
            return
        self.seen_changed.add((kind, key))
        self.changed[kind] = self.changed.get(kind, 0) + 1

    def row(self) -> dict[str, Any]:
        counts = [r + f for r, f in zip(self.reads, self.files, strict=True)]
        worst = sorted(zip(counts, self.files, self.keys, strict=True), reverse=True)[:5]
        return {
            "step": self.name,
            "worst": worst,
            "ran": len(self.reads),
            "reused": self.reused,
            "reads": sorted(r + f for r, f in zip(self.reads, self.files, strict=True)),
            "files": sorted(self.files),
            "run": [round(self.run_wall, 4), round(self.run_cpu, 4)],
            "check": [round(self.check_wall, 4), round(self.check_cpu, 4)],
            "changed": self.changed,
        }


def encode_outputs(outputs: list[Output]) -> list[Any] | None:
    """Edges as JSON rows, an edge object met again as the index of its first row; None when an
    output is a refinement, which names an edge by its run-local handle."""
    rows: list[Any] = []
    seen: dict[int, int] = {}
    for output in outputs:
        if not isinstance(output, Edge):
            return None
        at = seen.get(id(output))
        if at is not None:
            rows.append(at)
            continue
        seen[id(output)] = len(rows)
        site = output.site
        rows.append(
            [
                output.kind,
                [site.path, site.module, site.scope, site.line, site.column],
                output.surface,
                [[target.module, target.symbol] for target in output.targets],
                output.resolution.value,
                sorted(output.contexts),
                output.producer,
                [[hop.module, hop.symbol] for hop in output.via],
                output.use,
                output.shape,
                output.shape_detail,
                [list(pair) for pair in output.attrs],
            ]
        )
    return rows


def decode_outputs(rows: list[Any]) -> list[Output]:
    """The edges of `encode_outputs`, one object per row and the same object where it repeats."""
    out: list[Output] = []
    for row in rows:
        if isinstance(row, int):
            out.append(out[row])
            continue
        kind, site, surface, targets, resolution, contexts, producer, via, use, shape, detail, attrs = row
        out.append(
            Edge(
                kind,
                Site(*site),
                surface,
                tuple(EntityId(LANGUAGE_PYTHON, module, symbol) for module, symbol in targets),
                Resolution(resolution),
                frozenset(Context(context) for context in contexts),
                producer,
                tuple(EntityId(LANGUAGE_PYTHON, module, symbol) for module, symbol in via),
                use,
                shape,
                detail,
                tuple((name, value) for name, value in attrs),
            )
        )
    return out


class Part:
    """One part of a step's stored state: a table of reads, (kind, key, digest), and per item
    the indices of its reads, its encoded outputs and its data. Its reads are checked all at
    once, the first time an item of it is asked for."""

    def __init__(self, name: str, found: str, part: dict[str, Any]) -> None:
        self.name = name
        self.digest = found
        self.reads: list[list[str]] = part["reads"]
        self.items: dict[str, list[Any]] = part["items"]
        self.failing: set[int] | None = None

    def failed(self, indices: Iterable[int], tracer: Tracer) -> set[int]:
        """Of the reads at `indices`, those whose answer changed: file reads and reads answered
        by a map of digests are checked with no call per read."""
        files = tracer.files.keys if isinstance(tracer.files, FileKeysMap) else None
        maps, current = tracer.maps(), tracer.current
        failing = set()
        for at in indices:
            kind, key, wanted = self.reads[at]
            if kind == FILE and files is not None:
                held = files.get(key) == wanted
            elif kind in maps:
                held = maps[kind](key) == wanted
            else:
                held = current(kind, key) == wanted
            if not held:
                failing.add(at)
        return failing

    def failed_reads(self, tracer: Tracer) -> set[int]:
        """The indices of every read whose answer changed, checked once."""
        if self.failing is None:
            self.failing = self.failed(range(len(self.reads)), tracer)
        return self.failing

    @staticmethod
    def output(entry: object, failing: set[int]) -> ItemOutput | None:
        """An entry's stored output when none of its reads failed; None otherwise, and for an
        entry that does not decode."""
        if not isinstance(entry, list) or len(entry) != 3:
            return None
        try:
            if failing and not failing.isdisjoint(entry[0]):
                return None
            outputs, data = entry[1], entry[2]
            return ItemOutput(decode_outputs(outputs), data) if outputs or data is not None else NOTHING
        except Exception:  # noqa: BLE001 - a damaged entry is a miss: the item runs again
            return None

    def reused(self, key: str, tracer: Tracer) -> ItemOutput | None:
        """One item's stored output, its own reads checked now: a fold is checked before the
        state it builds is taken, and the other items of its part read that state."""
        entry = self.items.get(key)
        try:
            failing = self.failed(entry[0] if isinstance(entry, list) else [], tracer)
        except Exception:  # noqa: BLE001 - a damaged read table is a miss
            return None
        return self.output(entry, failing)


def part_of(key: str) -> str:
    """The part of a step's state an item is stored in, by its key."""
    return str(zlib.crc32(key.encode()) % PARTS)


def body_digest(body: bytes) -> str:
    return hashlib.blake2b(body, digest_size=16).hexdigest()


def encode_body(value: object) -> tuple[str, bytes]:
    """A stored body: zlib-compressed JSON, and the digest of those bytes it is kept under."""
    body = zlib.compress(orjson.dumps(value), ZLIB_LEVEL)
    return body_digest(body), body


def decode_body(found: str, body: object) -> Any:
    """A stored body's JSON value, or None when its bytes do not check or do not decode."""
    if not isinstance(body, bytes) or body_digest(body) != found:
        return None
    try:
        return orjson.loads(zlib.decompress(body))
    except Exception:  # noqa: BLE001 - bytes that do not decode are a miss, whatever the error
        return None


class MemoStore(Protocol):
    def manifest(self, step: str) -> tuple[str, dict[str, str]] | None: ...

    def parts(self, digests: list[str]) -> dict[str, dict[str, Any]]: ...

    def save(self, written: list[Written]) -> None: ...

    def state(self) -> str: ...


@dataclass(frozen=True, slots=True)
class Written:
    """What a step leaves to store: its new manifest (part -> digest) with the bytes of each new
    part, or None when the manifest it read still stands (`used`)."""

    step: str
    manifest: dict[str, str] | None
    parts: dict[str, bytes]
    used: str | None


class StepMemo:
    """One step's view of the memo: the stored output of an item whose reads still hold, and the
    item that ran, with its reads, to store. Its state is split in parts by item key, so a run
    that changes a few items writes only their parts. It reads the newest state only."""

    def __init__(
        self,
        name: str,
        key: str,
        store: MemoStore | None,
        stats: StepStats | None,
        tracer: Tracer,
        dropped: frozenset[str] = frozenset(),
    ) -> None:
        self.name = name
        self.tracer = tracer
        self.dropped = dropped
        self.key = key
        self.store = store
        self.stats = stats
        self.manifest: tuple[str, dict[str, str]] | None = None
        self.loaded: dict[str, Part] | None = None
        self.reused: dict[str, Part] = {}  # item key -> the part its stored output came from
        self.fresh: dict[str, dict[str, list[Any]]] = {}  # part -> item key -> the entry of an item that ran
        self.dirty: set[str] = set()
        self.pending: list[Written] = []
        self.threads = 1
        self.hit = False
        self.inputs: Inputs | None = None
        # The items a subscription build took from its subscriptions without running them.
        self.carried: set[str] = set()

    def parts(self) -> dict[str, Part]:
        if self.loaded is None:
            self.loaded = {}
            if self.store is not None:
                self.manifest = self.store.manifest(self.key)
            if self.manifest is not None and self.store is not None:
                found = self.store.parts(sorted(set(self.manifest[1].values())))
                for name, digest_of in self.manifest[1].items():
                    stored = found.get(digest_of)
                    if stored is not None:
                        self.loaded[name] = Part(name, digest_of, stored)
        return self.loaded

    def stored(self, key: str) -> ItemOutput | None:
        part = self.parts().get(part_of(key))
        found = part.reused(key, self.tracer) if part is not None else None
        if found is not None:
            assert part is not None
            self.reused[key] = part
        return found

    def stored_all(self, keys: list[str]) -> dict[str, ItemOutput]:
        """`stored` for each of `keys`, part by part: the items whose stored output holds."""
        found: dict[str, ItemOutput] = {}
        wanted = set(keys)
        for part in self.parts().values():
            try:
                failing = part.failed_reads(self.tracer)
            except Exception:  # noqa: BLE001 - a damaged read table is a miss for the whole part
                continue
            if self.stats is not None:
                for at in failing:
                    self.stats.count_changed(*part.reads[at][:2])
            pack_work("memo_entries", len(part.items))
            for key, entry in part.items.items():
                if key not in wanted:
                    continue
                output = part.output(entry, failing)
                if output is not None:
                    found[key] = output
                    self.reused[key] = part
        return found

    def keep(self, key: str, reads: Frame, result: ItemOutput) -> ItemOutput:
        """Records an item that ran. Its data comes back as the store gives it, so a later take
        sees the same values whether the item ran or was reused."""
        if self.dropped:
            reads = self.without_dropped(reads)
        if self.stats is not None:
            self.stats.reads.append(len(reads.reads))
            self.stats.files.append(len(reads.files))
            self.stats.keys.append(key)
        if self.store is None:
            return result
        part = part_of(key)
        self.dirty.add(part)
        stored = self.tracer.stored_reads(reads)
        outputs = encode_outputs(result.outputs)
        try:
            data = orjson.loads(orjson.dumps(result.data))
        except TypeError:
            return result
        if stored is not None and outputs is not None:
            self.fresh.setdefault(part, {})[key] = [stored, outputs, data]
        return ItemOutput(result.outputs, data)

    def carry(self) -> None:
        """Keeps the stored frames of the items a subscription build did not run (`carried`), so
        a later build that reuses items by their frames alone still finds them. An item with no
        stored frame stays out: that build runs it. A stored frame checks its own reads when it is
        reused, so one older than the subscription's state costs a run, never a wrong output."""
        ran = {key for entries in self.fresh.values() for key in entries}
        carried = self.carried - ran
        self.carried = set()
        if not carried:
            return
        parts = self.parts()
        for key in carried:
            part = parts.get(part_of(key))
            if part is not None and key in part.items:
                self.reused[key] = part

    def without_dropped(self, reads: Frame) -> Frame:
        """An item's reads less those `HOGLINT_PACK_MEMO_DROP` leaves out."""
        if ALL_KINDS in self.dropped:
            return Frame()
        kept = {read for read in reads.reads if read[0] not in self.dropped}
        return Frame(kept, set() if FILE in self.dropped else reads.files)

    def written(self) -> Written:
        """The step's new state, made once its items ran: a part that holds an item that ran,
        or lost an item, is made again; the rest keep their digests. The parts read are let go."""
        old = self.manifest[1] if self.manifest is not None else {}
        loaded = self.loaded or {}
        kept: dict[str, list[str]] = {}
        for key, part in self.reused.items():
            kept.setdefault(part.name, []).append(key)
        dirty = set(self.dirty)
        for name, part in loaded.items():
            if len(kept.get(name, ())) != len(part.items):
                dirty.add(name)
        for name in old:
            if name not in loaded:
                dirty.add(name)
        manifest: dict[str, str] = {}
        new: dict[str, bytes] = {}
        for name in sorted(set(kept) | set(self.fresh)):
            if name not in dirty:
                manifest[name] = old[name]
                continue
            fresh = self.fresh.get(name, {})
            found, body = encode_body(self.part_state([*kept.get(name, ()), *fresh], fresh))
            manifest[name] = found
            new[found] = body
        self.loaded = None
        self.reused.clear()
        self.fresh.clear()
        used = self.manifest[0] if self.manifest is not None else None
        if self.manifest is not None and manifest == old:
            return Written(self.key, None, {}, used)
        return Written(self.key, manifest, new, used)

    def part_state(self, keys: list[str], fresh: dict[str, list[Any]]) -> dict[str, Any]:
        """One part's state: the items of `keys`, each reused or in `fresh`, over one read table."""
        table: dict[tuple[str, ...], int] = {}
        reads: list[list[str]] = []
        items: dict[str, list[Any]] = {}
        for key in keys:
            part = self.reused.get(key)
            if part is None:
                triples, outputs, data = fresh[key]
            else:
                indices, outputs, data = part.items[key]
                triples = [part.reads[at] for at in indices]
            positions = []
            for triple in triples:
                found = table.get(tuple(triple))
                if found is None:
                    found = table[tuple(triple)] = len(reads)
                    reads.append(triple)
                positions.append(found)
            items[key] = [positions, outputs, data]
        return {"reads": reads, "items": items}


MEMO_FILL = "hoglint: the pack memo is empty, so this check fills it. This check is slower than the next ones.\n"


class PackMemo:
    """The memo of one run's packs, and the tracer of its items' reads. A step's states are stored
    under its name and `policy`, the digest of everything outside the snapshot its items depend
    on. `HOGLINT_PACK_MEMO=off` runs items with no memo, so with no frames, and reads and writes
    nothing; `trace` runs them in frames and stores nothing. `stats` names a file that gets one
    JSON line per step. `dropped` is the test-only list of `HOGLINT_PACK_MEMO_DROP`: read kinds
    left out of every kept item."""

    def __init__(
        self,
        store: MemoStore | None,
        policy: str,
        stats: str = "",
        dropped: str = "",
        *,
        staged: bool = False,
        threads: int = 1,
    ) -> None:
        self.staged = staged
        self.threads = threads
        self.tracer = Tracer(subscriptions=staged and store is not None and not dropped)
        self.dropped = frozenset(filter(None, dropped.split(",")))
        self.store = store
        self.policy = policy
        self.stats_path = stats
        self.stats: list[StepStats] = []
        self.written: list[Written] = []
        self.found_state = False
        self.inputs: Inputs | None = None

    def step(self, name: str, stored: bool = True) -> StepMemo | None:
        """A step's memo. A step that is not `stored` keeps nothing, so with no stats it gets none:
        its items run in no frame (`ProducerPlan.frame`)."""
        if not stored and not self.stats_path:
            return None
        stats = None
        if self.stats_path:
            stats = StepStats(name)
            self.stats.append(stats)
        step = StepMemo(
            name, digest([self.policy, name]), self.store if stored else None, stats, self.tracer, self.dropped
        )

        files = self.tracer.files
        # Only staged builds consume the reverse index. Full scans reuse item frames
        # directly, including across both sides of a comparison.
        if self.staged and step.store and isinstance(files, FileKeysMap) and not self.dropped:
            from hoglint.core.subscriptions import Inputs  # noqa: PLC0415 - mutual types

            step.threads = self.threads
            if self.inputs is None:
                self.inputs = Inputs(step, files, self.policy)
                self.written.append(self.inputs.pages.written())
            step.inputs = self.inputs
        return step

    def end_step(self, step: StepMemo | None) -> None:
        """Makes a step's new state once its items ran, so the parts it read are let go before
        the next step runs. A subscription step stores its item frames too: a later build with
        no capture reuses the pack outputs by frames alone."""
        if step is None or step.store is None:
            return
        if step.inputs is not None:
            self.found_state |= step.hit
            self.written.extend(step.pending)
        else:
            self.found_state = self.found_state or step.manifest is not None
        try:
            if step.inputs is not None:
                step.carry()
            self.written.append(step.written())
        except Exception as error:  # noqa: BLE001 - the memo is a cache: it never fails a run
            sys.stderr.write(f"hoglint: the pack memo of a step could not be made, so it is not stored: {error}\n")

    def end_trace(self) -> None:
        """Lets go of what the tracer answers by: its verifiers refer to their owners, which refer
        to the tracer, so the pack phase's objects would sit in cycles until the process exits."""
        self.tracer.verifiers.clear()
        self.tracer.answers.clear()
        self.tracer.files = None
        self.tracer.dependencies = None
        self.tracer.prefetch = None

    def flush(self) -> None:
        """Writes the steps' new states, after every pack ran. A run that found no state of any
        step fills an empty memo, and says so (D90)."""
        if self.store is not None:
            if self.written and not self.found_state and self.store.state() == "open":
                sys.stderr.write(MEMO_FILL)
            try:
                self.store.save(self.written)
            except Exception as error:  # noqa: BLE001 - the memo is a cache: it never fails a run
                sys.stderr.write(f"hoglint: the pack memo could not be written, so it is left as it was: {error}\n")
        self.written.clear()
        self.write_stats()
        self.end_trace()

    def write_stats(self) -> None:
        if not self.stats_path or not self.stats:
            return
        with open(self.stats_path, "ab") as handle:
            handle.writelines(orjson.dumps(stats.row()) + b"\n" for stats in self.stats)
        self.stats.clear()


class ItemRun:
    """Runs one step's items, each in a frame of its own when there is a memo. The items of
    `keys` run in key order, or in the order `order` gives them (tests: no item may depend on
    another); their data is taken and their output kept in key order either way."""

    def __init__(
        self, items: StepItems, memo: StepMemo | None = None, order: Callable[[list[str]], list[str]] | None = None
    ) -> None:
        self.items = items
        self.memo = memo
        self.order = order

    def traced_run(self, memo: StepMemo, key: str) -> ItemOutput:
        with memo.tracer.frame() as reads:
            result = self.items.run_item(key)
        return memo.keep(key, reads, result)

    def run(self, key: str) -> ItemOutput:
        count("pack_items_run")
        begin_item()
        memo = self.memo
        if memo is None:
            return self.items.run_item(key)
        if memo.stats is None:
            return self.traced_run(memo, key)
        return memo.stats.timed(False, lambda: self.traced_run(memo, key))

    def reused(self, key: str) -> ItemOutput | None:
        memo = self.memo
        if memo is None:
            return None
        if memo.stats is None:
            result = memo.stored(key)
            reused_items(int(result is not None))
            return result
        found = memo.stats.timed(True, lambda: memo.stored(key))
        memo.stats.reused += found is not None
        return found

    def reused_all(self, keys: list[str]) -> dict[str, ItemOutput]:
        memo = self.memo
        if memo is None:
            return {}
        if memo.stats is None:
            return memo.stored_all(keys)
        found = memo.stats.timed(True, lambda: memo.stored_all(keys))
        memo.stats.reused += len(found)
        return found

    def keyed_outputs(self) -> list[tuple[str, list[Made]]]:
        """The step's output by the item that made it, in order: the folds', the keys', then
        `finish`'s under no item (""). An edge's item is part of its address (D254)."""
        if self.memo is not None and self.memo.inputs is not None and self.order is None:
            from hoglint.core.subscriptions import keyed  # noqa: PLC0415 - mutual types

            return keyed(self, self.memo, self.memo.inputs)
        out: list[tuple[str, list[Made]]] = []
        for key in self.items.folds():
            result = self.reused(key) or self.run(key)
            self.items.take(key, result.data)
            out.append((key, list(result.outputs)))
        keys = list(self.items.keys())
        found = self.reused_all(keys)
        if self.memo is not None:
            reused_items(len(found))
        self.items.prepare([key for key in keys if key not in found])
        order = keys if self.order is None else self.order(keys)
        made = {key: found.get(key) or self.run(key) for key in order}
        for key in keys:
            result = made[key]
            if result.data is not None or not getattr(self.items, "sparse_claims", False):
                self.items.take(key, result.data)
            out.append((key, list(result.outputs)))
        out.append(("", list(self.items.finish())))
        return out

    def outputs(self) -> list[Made]:
        return [item for _, made in self.keyed_outputs() for item in made]
