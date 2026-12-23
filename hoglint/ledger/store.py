"""The hoglint cache root, the run summary store, and extractor binaries by native id.

Root: `$XDG_CACHE_HOME/hoglint`, else `~/.cache/hoglint`, one per machine and shared by every
worktree. It holds the fact cache (`facts/`, namespaced by the `[facts]` id), run summaries
(`summaries/`), the inputs digests of known trees (`inputs/`, see inputs.py), answers stored by
the content they depend on (`answers/`, see cache.py), the change store (`changes/`, see
hoglint/native/answer_store.py) and the quick check's index (`focused/`, see
hoglint/focused/index.py), extractor binaries (`extractors/`) and the engines base commits pin
(`engines/`, see `EngineInstalls` in cli.py). `extractors/` and
`engines/` hold executable content: they are never part of a store copied from another machine
(docs/design/06-fact-cache-and-summaries.md says what is).

Summaries: one manifest per exact key, `summaries/<engine id>/<inputs>/<policy>-<framework>.json`,
and its sections, `summaries/<engine id>/sections/<sha>.zst`. The key is the envelope (inputs
digest, engine id, policy hash, framework digest; see `envelope.py`), and the engine id names the
namespace, so an old engine's summaries age out together. The manifest is JSON: the protocol, the
envelope section inline, and the sha256 (first 32 hex) of every other section's JSON (see
`SUMMARY_SECTIONS` in scan.py). A section file is that JSON, zstd-compressed, named by its own
hash: a reader loads only the sections it reads (a baseline reads incompletes only), and a section
equal to a stored one is never written twice. `get` answers only the exact key, and the envelope
inside the manifest must match it too: a corrupt or missing file, another protocol or another
envelope is a miss, never a result. A summary of a working tree has no inputs digest and is never
stored. Nor is a summary of a run where a producer, a provider or a reader failed (an extractor
cause): the failure can come from outside the key (memory, a full disk, a bug), so the next run
with the same key could get another answer. `get` reads such a summary, written by an older
engine, as a miss. The ledger never stands in for a summary: it lacks incompletes, triples,
couplings and every finding the ledger does not count. A CI job may later publish summaries of master trees as
`hoglint summary export` files (the whole summary in one zstd JSON file) for readers to import by
`Envelope.key`; nothing here fetches or publishes.

Pruning: the first store use of each day removes every file under the root that is older than
30 days, then the oldest files until the root holds 1 GB at most. A summary hit refreshes the
file's time, so a summary in use stays. A fact cache entry that goes away is only a re-parse.
An engine install (`engines/<version>-py<X.Y>`) and an extractor (`extractors/<native id>`) are one unit
each, kept or removed whole by their last use (`Unit`): a file-by-file prune left installs with
half their files, and an install's files keep the old times its wheel gave them.
The first process of the day to create that day's mark (`O_EXCL`) prunes; the others do not.

The store is a cache, so it never fails a run (D28): an I/O error in a read, a write or the
prune warns once on stderr, and the run goes on without the store. A file that is not there is
a miss, not an error.
"""

from __future__ import annotations

import os
import time
import shutil
import hashlib
import datetime
import tempfile
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import orjson
from compression import zstd

from hoglint.facts import BINARY_NAME
from hoglint.ledger.cache import (
    CHANGE_STORE,
    ENGINES,
    EXTRACTOR_STORE,
    EXTRACTORS,
    FACTS as FACTS,  # noqa: PLC0414 - an explicit re-export: the replay reads the store directories from here
    MEMO as MEMO,  # noqa: PLC0414 - an explicit re-export, as FACTS
    STORES,
    SUMMARIES,
    SUMMARY_STORE,
    WARM_LOCKS,
    RunStores,
    StoreList,
    cache_root,
    write_atomic,
)
from hoglint.ledger.envelope import NATIVE, PROTOCOL, BinaryIds, EngineError, Envelope
from hoglint.ledger.records import FindingIndex
from hoglint.ledger.scan import ALL_SECTIONS, ZSTD_LEVEL, ProtocolError, ScanSummary
from hoglint.project_python import ProjectPython

ENVELOPE_SECTION = "envelope"
INCOMPLETES_SECTION = "incompletes"
SECTION_DIGEST_CHARS = 32
MAX_BYTES = 1024**3
MAX_AGE = datetime.timedelta(days=30)
PRUNED_MARK = ".pruned-"  # then the day, one mark per day
# The directories whose entries the prune keeps or removes whole, each by its last use.
WHOLE_UNITS = (ENGINES, EXTRACTORS)
# The file a use of a unit touches; the unit's last use is its time, or the directory's own.
LAST_USED = ".last-used"
# A unit the prune moved aside to remove it; a later prune removes one that is left over.
REMOVING = ".removing-"


@dataclass(frozen=True)
class Walk:
    """Every file, as (modified time, size, path), and every directory under `top`, from one walk:
    a prune reads sizes, ages and empty directories from it instead of walking again."""

    top: Path
    files: list[tuple[float, int, Path]]
    directories: list[Path]

    @staticmethod
    def of(top: Path, skipped: Collection[Path] = ()) -> Walk:
        """The walk of `top`, without the `skipped` directories and everything under them."""
        files = []
        directories = []
        for parent, subdirectories, names in os.walk(top):
            here = Path(parent)
            directories.append(here)
            subdirectories[:] = [name for name in subdirectories if here / name not in skipped]
            for name in names:
                path = here / name
                try:
                    stat = path.stat()
                except OSError:
                    continue
                files.append((stat.st_mtime, stat.st_size, path))
        return Walk(top, files, directories)

    def remove_empty_directories(self, cutoff: float, emptied: set[Path] | None = None) -> None:
        """Removes the empty directories under `top`, deepest first, that nothing changed since
        `cutoff`: a run about to write into a new one keeps it. With `emptied` (the directories a
        prune emptied), those go whatever their age, and so does each parent a removal empties."""
        for directory in sorted(self.directories, key=lambda path: len(path.parts), reverse=True):
            if directory == self.top:
                continue
            try:
                if any(directory.iterdir()):
                    continue
                if (emptied is None or directory not in emptied) and directory.stat().st_mtime >= cutoff:
                    continue
                directory.rmdir()
            except OSError:
                continue
            if emptied is not None:
                emptied.add(directory.parent)


@dataclass(frozen=True)
class Unit:
    """An entry of a `WHOLE_UNITS` directory, kept or removed whole: an engine install or an
    extractor with one file gone is broken, and an install's files keep the times its wheel gave
    them, so no file's time says when the unit was last used."""

    path: Path
    last_used: float
    size: int

    @staticmethod
    def mark_used(directory: Path) -> None:
        """Records a use of the unit, so the prune keeps it. A cache that cannot take the mark
        only lets the prune remove the unit sooner, which costs a fresh install."""
        try:
            (directory / LAST_USED).touch()
        except OSError:
            return

    @staticmethod
    def of(path: Path) -> Unit | None:
        """The unit at `path`: its last use is the newer of its own time and its mark's (a unit
        never marked was last used when it was made), its size the sum of its files. None when it
        is gone."""
        try:
            stat = path.stat()
        except OSError:
            return None
        if not path.is_dir():
            return Unit(path, stat.st_mtime, stat.st_size)
        walk = Walk.of(path)
        marks = [modified for modified, _, file in walk.files if file == path / LAST_USED]
        return Unit(path, max([stat.st_mtime, *marks]), sum(size for _, size, _ in walk.files))

    @staticmethod
    def all_under(root: Path) -> list[Unit]:
        out = []
        for top in WHOLE_UNITS:
            try:
                children = sorted((root / top).iterdir())
            except OSError:
                continue
            for child in children:
                unit = Unit.of(child)
                if unit is not None:
                    out.append(unit)
        return out

    def remove(self) -> bool:
        """Moves the unit aside in one rename, then deletes it, so its path holds a whole unit
        or none: a reader never finds part of one. A unit that cannot be moved stays. True when
        its bytes are gone; False when it stays, or when part of it is left aside for the next
        prune, so the caller never counts bytes that are still on disk."""
        if not self.path.is_dir():
            self.path.unlink(missing_ok=True)
            return True
        aside = self.path
        if not self.path.name.startswith(REMOVING):
            aside = self.path.with_name(f"{REMOVING}{self.path.name}-{os.getpid()}-{time.monotonic_ns()}")
            try:
                self.path.rename(aside)
            except OSError:
                return False
        shutil.rmtree(aside, ignore_errors=True)
        return not aside.exists()


class CacheRoot:
    """Keeps the cache root within its age and size bounds, once a day. A store that prunes
    itself (`StoreList.pruned_apart`: the fact cache and the pack memo, `hoglint/native/factdb.py`)
    deletes a database only with its `-wal` and `-shm` files, so this one never walks it."""

    def __init__(
        self,
        root: Path,
        max_bytes: int = MAX_BYTES,
        max_age: datetime.timedelta = MAX_AGE,
        listed: StoreList = STORES,
    ) -> None:
        self.root = root
        self.max_bytes = max_bytes
        self.max_age = max_age
        self.listed = listed

    def claim(self, stamp: str) -> bool:
        """Creates the day's mark; False when another run created it first, or when a run of a
        later day pruned already (a run started before midnight that ends after it). Only marks
        of earlier days go."""
        self.root.mkdir(parents=True, exist_ok=True)
        mark = f"{PRUNED_MARK}{stamp}"
        if any(other.name > mark for other in self.root.glob(f"{PRUNED_MARK}*")):
            return False
        try:
            os.close(os.open(self.root / mark, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        except FileExistsError:
            return False
        for old in self.root.glob(f"{PRUNED_MARK}*"):
            if old.name < mark:
                old.unlink(missing_ok=True)
        return True

    def prune_daily(self, today: datetime.date | None = None) -> bool:
        """Prunes when this run is the first of the day to claim the prune."""
        if not self.claim((today or datetime.date.today()).isoformat()):
            return False
        self.prune()
        return True

    def prune(self, now: float | None = None) -> None:
        """Deletes the files and units (`Unit`) older than the age bound, then the least recently
        used until the root is within the size bound, then the empty directories made before the
        age bound. A unit counts its whole size, and goes whole; one that cannot be removed counts
        on, so the prune goes on to the next. The marks stay, and so do the warm locks
        (`WARM_LOCKS`)."""
        current = time.time() if now is None else now
        changes = self.root / CHANGE_STORE
        if changes.parent.is_dir():
            from hoglint.native.answer_store import expire  # noqa: PLC0415 - only for an existing store

            expire(changes, current)
        cutoff = current - self.max_age.total_seconds()
        skipped = (*self.listed.pruned_apart(), *WHOLE_UNITS, WARM_LOCKS)
        walk = Walk.of(self.root, skipped=tuple(self.root / directory for directory in skipped))
        entries = [
            Unit(path, modified, size)
            for modified, size, path in walk.files
            if not (path.parent == self.root and path.name.startswith(PRUNED_MARK))
        ]
        entries += Unit.all_under(self.root)
        kept = []
        for entry in entries:
            if entry.last_used < cutoff or entry.path.name.startswith(REMOVING):
                entry.remove()
            else:
                kept.append(entry)
        total = sum(entry.size for entry in kept)
        for entry in sorted(kept, key=lambda entry: entry.last_used):
            if total <= self.max_bytes:
                break
            # A unit that stays still takes its bytes: the next entry goes in its place.
            if entry.remove():
                total -= entry.size
        walk.remove_empty_directories(cutoff)


class SummaryStore:
    """`broken` is set by the first I/O error: from then on every read misses and nothing is
    written."""

    def __init__(self, root: Path | None = None, stores: RunStores | None = None) -> None:
        self.stores = stores or RunStores.of_environment()
        self.cache = CacheRoot(root or cache_root(), listed=self.stores.listed)
        self.root = self.cache.root / SUMMARIES
        self.pruned = False
        self.broken = False
        # Sections decoded in this process by file, whose name is their digest: a check reads
        # the same ones for its baseline and for its stored summary.
        self.sections: dict[Path, dict[str, Any]] = {}

    def fail(self, what: str, error: OSError) -> None:
        self.broken = True
        self.stores.fail(SUMMARY_STORE.name, error, what)

    def prune_once(self) -> None:
        if self.pruned or self.broken:
            return
        self.pruned = True
        try:
            self.cache.prune_daily()
        except OSError as error:
            self.fail("pruning", error)

    @staticmethod
    def touch(path: Path) -> None:
        """Refreshes a file's time, so the pruner keeps it. A file pruned meanwhile needs none."""
        try:
            os.utime(path)
        except FileNotFoundError:
            return

    def path(self, key: Envelope) -> Path:
        return self.root / key.engine / key.inputs / f"{key.policy}-{key.framework}.json"

    def section_path(self, key: Envelope, digest: str) -> Path:
        return self.root / key.engine / "sections" / f"{digest}.zst"

    @staticmethod
    def same_builtins(summary: ScanSummary) -> bool:
        """Whether the summary read the builtin names the project's Python holds. The key's
        framework part keeps the formula older engines use (envelope.py), so the names are
        checked here; a summary of an older engine records none and is read as before."""
        return not summary.builtins or summary.builtins == ProjectPython.current().builtins_digest()

    def get(self, key: Envelope, sections: frozenset[str] = ALL_SECTIONS) -> ScanSummary | None:
        """The stored summary with exactly this key, holding `sections` and the envelope, else None.
        The incompletes are always read: a summary with an extractor failure is a miss."""
        self.prune_once()
        if not key.inputs or self.broken:
            return None
        self.stores.opened(SUMMARY_STORE.name)
        path = self.path(key)
        try:
            manifest = orjson.loads(path.read_bytes())
            parts = {ENVELOPE_SECTION: manifest["sections"][ENVELOPE_SECTION]}
            for name in sorted((sections | {INCOMPLETES_SECTION}) - {ENVELOPE_SECTION}):
                parts[name] = self.read_section(key, manifest["sections"][name])
            summary = ScanSummary.from_sections(parts)
            if "declarations" in parts:
                section = parts["declarations"]
                if section["snapshot"] != key.to_json() or section["python"] != summary.builtins:
                    return None
                names = section["names"]
                if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
                    return None
                summary.declarations = names
            if "projection" in parts:
                index = FindingIndex()
                new, index.sites, index.debt, index.unplaced, index.accepted = parts["projection"]["places"]
                index.new = {at: (name, tuple(identity)) for at, name, identity in new}
                summary.findings.index = index
            if "line_scope" in parts:
                summary.findings.head_paths = {
                    (rule, tuple(identity)): set(paths) for rule, identity, paths in parts["line_scope"]["paths"]
                }
            if summary.envelope != key or summary.extractor_failed or not self.same_builtins(summary):
                return None
            self.touch(path)
        except FileNotFoundError:
            return None
        except OSError as error:
            self.fail("reading a summary", error)
            return None
        except (KeyError, TypeError, ValueError, ProtocolError, zstd.ZstdError):
            return None
        return summary

    def read_section(self, key: Envelope, digest: str) -> dict[str, Any]:
        path = self.section_path(key, digest)
        found = self.sections.get(path)
        if found is not None:
            return found
        raw = zstd.decompress(path.read_bytes())
        if hashlib.sha256(raw).hexdigest()[:SECTION_DIGEST_CHARS] != digest:
            raise ValueError(f"{path} does not hold the section its name says")
        self.touch(path)
        part = orjson.loads(raw)
        if not isinstance(part, dict):
            raise ValueError(f"{path} is not a summary section")
        self.sections[path] = part
        return part

    def put(self, key: Envelope, summary: ScanSummary) -> Path | None:
        """Stores a summary under its own envelope. A summary with no inputs digest is not stored,
        and nor is one of a run that could not read a source, or where an extractor failed: it may
        hold less than the tree. Only the sections no stored summary holds yet are written."""
        if summary.envelope != key:
            raise ValueError(f"a summary of {summary.envelope} cannot be stored under {key}")
        self.prune_once()
        if not key.inputs or summary.unread or summary.extractor_failed or self.broken:
            return None
        self.stores.opened(SUMMARY_STORE.name)
        try:
            return self.write(key, summary)
        except OSError as error:
            self.fail("writing a summary", error)
            return None

    def write(self, key: Envelope, summary: ScanSummary) -> Path:
        parts = summary.to_sections()
        # Comparisons and ordinary full scans have no staged projection.
        index = summary.findings.index
        if index is not None and self.stores.on("changes"):
            if summary.declarations is not None:
                parts["declarations"] = {
                    "snapshot": key.to_json(),
                    "python": summary.builtins,
                    "names": summary.declarations,
                }
            if index.chunks:
                parts["findings"]["findings"] = orjson.Fragment(b"[" + b",".join(index.chunks) + b"]")
            parts["projection"] = {
                "places": [
                    [[i, name, identity] for i, (name, identity) in index.new.items()],
                    index.sites,
                    index.debt,
                    index.unplaced,
                    index.accepted,
                ]
            }
            # Extra section in the same manifest. A missing or damaged
            # projection falls back to the full findings, never empty paths.
            if not index.paths:
                paths = summary.findings.witness_paths(frozenset(rule for rule, _ in summary.lines))
                evidence = [[rule, key, sorted(files)] for (rule, key), files in paths.items()]
            else:
                evidence = index.paths
            parts["line_scope"] = {"lines": parts["findings"]["lines"], "paths": evidence}
        manifest: dict[str, Any] = {ENVELOPE_SECTION: parts.pop(ENVELOPE_SECTION)}
        for name, part in parts.items():
            raw = orjson.dumps(part)
            digest = hashlib.sha256(raw).hexdigest()[:SECTION_DIGEST_CHARS]
            section = self.section_path(key, digest)
            if section.is_file():
                self.touch(section)
            else:
                write_atomic(section, zstd.compress(raw, ZSTD_LEVEL))
            manifest[name] = digest
        path = self.path(key)
        write_atomic(path, orjson.dumps({"protocol": PROTOCOL, "sections": manifest}))
        return path


class ExtractorStore:
    def __init__(self, root: Path | None = None, stores: RunStores | None = None) -> None:
        self.root = root or cache_root() / EXTRACTORS
        self.stores = stores or RunStores.of_environment()

    def path(self, native_id: str) -> Path:
        return self.root / native_id / BINARY_NAME

    def find(self, native_id: str) -> Path | None:
        path = self.path(native_id)
        self.stores.opened(EXTRACTOR_STORE.name)
        if not path.is_file():
            return None
        try:
            if BinaryIds.of(path, NATIVE) != native_id:
                return None
        except EngineError:
            return None
        Unit.mark_used(path.parent)
        return path

    def keep(self, binary: Path, native_id: str) -> None:
        """Copies a binary in under its native id, unless one is already there. A cache that
        cannot take it only means a later base engine is not found there."""
        path = self.path(native_id)
        self.stores.opened(EXTRACTOR_STORE.name)
        if path.is_file():
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".extractor-")
            os.close(handle)
            shutil.copy(binary, temporary)
            Path(temporary).replace(path)
            Unit.mark_used(path.parent)
        except OSError as error:
            self.stores.fail(EXTRACTOR_STORE.name, error, "keeping the extractor")
