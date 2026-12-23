"""Checksummed, content-addressed sections for live staged checks.

A missing key on a verified page is absence. A missing page or section
invalidates the prediction. Readers pin one SQLite snapshot. Retention commits before admission.
A reader sees all or none of the new root and its sections.
"""

from __future__ import annotations

import os
import re
import time
import zlib
import fcntl
import struct
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from hashlib import sha256
from itertools import batched, chain
from pathlib import Path
from typing import Protocol

# Keep a short rebase history independently for each concurrent checkout.
KEEP = 8
IDLE_SECONDS = 30 * 86400
# Limit both the number of page reads and the number of reference
# decrements. A single day-sized root may retire thousands of pages.
RECLAIM_PAGES = 12
RECLAIM_REFS = 1024
# SQLite counts free pages against this limit, so backlog cannot grow
# the database indefinitely. Leave headroom for the WAL between writes.
MAX_DATABASE = 2_000_000_000
WAL_BUDGET = 16_000_000
# How long a connection waits for another's lock.
BUSY_TIMEOUT = 1
# How long a store's setup pauses before it tries again after SQLite turned it down as locked.
SETUP_PAUSE = 0.01
# See binding/src/answers.rs. A flat array of page hashes makes a negative
# probe require at most one additional read after opening the root.
PAGE_COUNT = 4096
EMPTY = sha256(b"").digest()
ENTRY = struct.Struct("32s32s")
DIRECTORY = struct.Struct("32s" * PAGE_COUNT)
SCHEMA = """
CREATE TABLE IF NOT EXISTS interfaces(slot INTEGER PRIMARY KEY, digest BLOB NOT NULL, body BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS objects(digest BLOB PRIMARY KEY, body BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS refs(digest BLOB PRIMARY KEY, n INTEGER NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS pages(digest BLOB PRIMARY KEY, body BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS retired(digest BLOB PRIMARY KEY, released INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS roots(
    id INTEGER PRIMARY KEY, created INTEGER NOT NULL DEFAULT (unixepoch()), checkout TEXT NOT NULL, identity TEXT NOT NULL,
    body BLOB NOT NULL, digest BLOB NOT NULL, UNIQUE(checkout,identity)
);
"""


class Sections(Protocol):
    directory: bytes

    def page(self, index: int) -> bytes: ...
    def body(self, digest: bytes) -> bytes: ...
    def get(self, key: str) -> bytes | None: ...


# The exceptions that end the process or a generator: a fallback that catches every error to
# run the full check instead re-raises these first.
EXITS = (KeyboardInterrupt, SystemExit, GeneratorExit)


class Miss(Exception):
    """The prediction must include every file."""


class Damage(Miss):
    """The next full publication must rebuild the directory."""


@contextmanager
def store_lock(path: Path, mode: int) -> Iterator[None]:
    # The observer can skip a check. It cannot wait for an unbounded
    # stream of new readers or an integrity check under the exclusive lock.
    with path.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, mode | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise Miss("change store busy") from error
        yield


UNIT = re.compile(r"v([0-9]+)\.sqlite(?:-wal|-shm|-journal)?")


def expire(path: Path, now: float) -> None:
    """Retire an abandoned database only when the entire unit is idle."""
    try:
        if not path.parent.is_dir():
            return
        with store_lock(path, fcntl.LOCK_EX):
            for suffix in ("", "-wal", "-shm", "-journal"):
                try:
                    if Path(str(path) + suffix).stat().st_mtime >= now - IDLE_SECONDS:
                        return
                except FileNotFoundError:
                    continue
            discard(path)
    except (OSError, Miss):
        return


def prune_versions(path: Path) -> int:
    # A newer checkout may be using the same cache. Never remove its
    # store, and count any files we cannot retire against our budget.
    active = UNIT.fullmatch(path.name)
    if active is None:
        return MAX_DATABASE
    units: set[Path] = set()
    for entry in path.parent.iterdir():
        match = UNIT.fullmatch(entry.name)
        if match and int(match[1]) < int(active[1]):
            unit = path.with_name(f"v{match[1]}.sqlite")
            units.add(unit)
    for unit in units:
        try:
            with store_lock(unit, fcntl.LOCK_EX):
                discard(unit)
        except Miss:
            continue
    reserved = 0
    for entry in path.parent.iterdir():
        if entry.name in {path.name, path.name + "-wal", path.name + "-shm"}:
            continue
        try:
            reserved += entry.lstat().st_size
        except FileNotFoundError:
            continue
    return MAX_DATABASE - reserved


def locked(error: sqlite3.OperationalError) -> bool:
    return (getattr(error, "sqlite_errorcode", 0) & 255) == sqlite3.SQLITE_BUSY


def set_up(setup: Callable[[], None], timeout: float) -> None:
    """Runs a store's setup, its journal mode and schema, until SQLite takes it or `timeout`
    seconds pass (the store's busy timeout). When two connections set up a new file, or switch a
    store to WAL, at the same moment, SQLite can turn one down with "database is locked" at once,
    without waiting its busy timeout: two checks that start together would then send one to the
    full check for a store it could have opened. Each step of a setup changes nothing the second
    time, so another try is safe."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            setup()
            return
        except sqlite3.OperationalError as error:
            if not locked(error) or time.monotonic() >= deadline:
                raise
        time.sleep(SETUP_PAUSE)


@contextmanager
def connect(path: Path) -> Iterator[sqlite3.Connection]:
    path.parent.mkdir(parents=True, exist_ok=True)
    budget = prune_versions(path)
    # A newer version can shrink the allowance below the physical
    # size. SQLite cannot lower max_page_count past that high water
    # mark. Retire our disposable unit only after all readers leave.
    if path.exists() and path.stat().st_size > budget:
        with store_lock(path, fcntl.LOCK_EX):
            if path.exists() and path.stat().st_size > budget:
                discard(path)
    if budget < 4096:
        raise Miss("change store capacity")
    with store_lock(path, fcntl.LOCK_SH), closing(sqlite3.connect(path, timeout=BUSY_TIMEOUT)) as db:
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        pages = db.execute(f"PRAGMA max_page_count={budget // page_size}").fetchone()[0]
        if pages * page_size > budget:
            raise Miss("change store capacity")

        def set_up_store() -> None:
            db.executescript(SCHEMA)
            # A new database starts in rollback mode. Appended pages need
            # no before-images, so the first root is written directly once.
            # Enable snapshot readers when a root exists. Never switch a
            # live database back, even during expiry or repair.
            if db.execute("SELECT 1 FROM roots LIMIT 1").fetchone():
                db.execute("PRAGMA journal_mode=WAL")

        set_up(set_up_store, BUSY_TIMEOUT)
        # Do not let a rollback strand spilled frames above the WAL
        # admission threshold while another reader pins its snapshot.
        db.execute("PRAGMA cache_spill=OFF")
        db.execute(f"PRAGMA journal_size_limit={WAL_BUDGET}")
        yield db


def quarantine(path: Path) -> None:
    with store_lock(path, fcntl.LOCK_EX):
        # Another writer might already have replaced the malformed file.
        try:
            with closing(sqlite3.connect(path, timeout=1)) as db:
                if db.execute("PRAGMA integrity_check(1)").fetchone() == ("ok",):
                    return
        except sqlite3.DatabaseError as error:
            if not corrupt(error):
                raise
        discard(path)


def discard(path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal", ""):
        Path(str(path) + suffix).unlink(missing_ok=True)


def corrupt(error: sqlite3.DatabaseError) -> bool:
    return (getattr(error, "sqlite_errorcode", 0) & 255) in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}


def directory(identity: str, data: bytes, digest: bytes) -> list[bytes]:
    if len(data) != PAGE_COUNT * 32 or sha256(identity.encode() + data).digest() != digest:
        raise Damage("damaged root")
    return list(DIRECTORY.unpack(data))


def directory_digest(reader: Reader) -> str:
    """The digest of a reader's root directory: what proves a later read is of the same root."""
    return sha256(b"".join(reader.directory)).hexdigest()


def read_page(db: sqlite3.Connection, digest: bytes) -> bytes:
    row = db.execute("SELECT body FROM pages WHERE digest=?", (digest,)).fetchone()
    if not row or sha256(row[0]).digest() != digest:
        raise Damage("damaged directory page")
    return row[0]


class Reader:
    def __init__(self, db: sqlite3.Connection, identity: str):
        self.db = db
        row = db.execute(
            "SELECT body,digest FROM roots WHERE identity=? ORDER BY id DESC LIMIT 1", (identity,)
        ).fetchone()
        if row is None:
            raise Miss("missing root")
        self.directory = directory(identity, *row)
        self.pages: dict[int, dict[bytes, bytes]] = {}
        self.bytes_read = len(row[0])
        self.values_read = 0

    def get(self, key: str) -> bytes | None:
        hashed = sha256(key.encode()).digest()
        bucket = int.from_bytes(hashed[:2], "big") >> 4
        page = self.directory[bucket]
        if page == EMPTY:
            return None
        if bucket not in self.pages:
            body = read_page(self.db, page)
            self.bytes_read += len(body)
            self.pages[bucket] = dict(ENTRY.iter_unpack(body))
        digest = self.pages[bucket].get(hashed)
        if digest is None:
            return None
        row = self.db.execute("SELECT body FROM objects WHERE digest=?", (digest,)).fetchone()
        if not row:
            raise Damage("missing section")
        try:
            body = row[0]
            if body.startswith(b"\x00R"):
                data = body[2:]
            else:
                data = body if body.startswith(b"HLZ4") else zlib.decompress(body)
        except zlib.error as error:
            raise Damage("damaged section") from error
        if sha256(data).digest() != digest:
            raise Damage("damaged section")
        self.bytes_read += len(row[0])
        self.values_read += 1
        return data


class Overlay:
    """Replace only touched pages of one verified parent. Untouched bodies
    stay in the store and must still be referenced at admission."""

    def __init__(self, parent: Reader, changes: Sections, removed: list[str]):
        self.changes = changes
        self.replacements: set[bytes] = set()
        self.parent = b"".join(parent.directory)
        self.pages: dict[int, bytes] = {}
        directory = parent.directory.copy()
        drops: dict[int, set[bytes]] = {}
        for name in removed:
            key = sha256(name.encode()).digest()
            drops.setdefault(int.from_bytes(key[:2], "big") >> 4, set()).add(key)
        root = changes.directory
        for i, old in enumerate(directory):
            changed = root[32 * i : 32 * i + 32]
            if changed == EMPTY and i not in drops:
                continue
            entries = dict(ENTRY.iter_unpack(read_page(parent.db, old))) if old != EMPTY else {}
            updates = dict(ENTRY.iter_unpack(changes.page(i)))
            self.replacements.update(value for key, value in updates.items() if entries.get(key) != value)
            for key in drops.get(i, ()):
                entries.pop(key, None)
            entries.update(updates)
            page = b"".join(k + v for k, v in sorted(entries.items()))
            directory[i] = sha256(page).digest()
            if directory[i] != old:
                self.pages[i] = page
        self.directory = b"".join(directory)

    def page(self, index: int) -> bytes:
        if index not in self.pages:
            raise Miss("parent page lost")
        return self.pages[index]

    def body(self, digest: bytes) -> bytes:
        try:
            return self.changes.body(digest)
        except ValueError as error:
            raise Damage("missing shared section") from error

    def get(self, key: str) -> bytes | None:
        raise Miss("partial directory is publication only")

    def verify(self, db: sqlite3.Connection, identity: str) -> None:
        if b"".join(Reader(db, identity).directory) != self.parent:
            raise Miss("parent replaced during publication")


def root_pages(db: sqlite3.Connection) -> dict[int, set[bytes]]:
    """The pages each stored root names, by row id. Inside one write transaction no other writer
    moves the roots, so a caller parses each root once and reads what remains after a delete
    from here (`still_named`)."""
    return {
        row_id: set(directory(identity, body, digest)) - {EMPTY}
        for row_id, identity, body, digest in db.execute("SELECT id,identity,body,digest FROM roots")
    }


def still_named(db: sqlite3.Connection, pages: dict[int, set[bytes]]) -> set[bytes]:
    """The pages that the roots still stored name, of `pages` (`root_pages`) taken before rows
    left in the same write transaction."""
    return set().union(*(pages[row_id] for (row_id,) in db.execute("SELECT id FROM roots")))


def retained(db: sqlite3.Connection) -> set[bytes]:
    return set().union(*root_pages(db).values())


def retire_departed(db: sqlite3.Connection, previous: set[bytes], current: set[bytes] | None = None) -> int:
    """Queues for reclaim the pages of `previous` (`retained` before rows left) that no root
    names now (`current`, else `retained`), and returns how many. A page left out of the queue
    stays stored with its references held: when a later root holds the same page, its insert
    fails, and the save that meets it rebuilds the change store, which drops every other index's
    root."""
    departed = previous - (retained(db) if current is None else current)
    db.executemany("INSERT INTO retired VALUES(?,0)", ((page,) for page in departed))
    return len(departed)


def update_pages(
    db: sqlite3.Connection, parts: Sections, previous: set[bytes], current: set[bytes], stats: dict[str, int]
) -> Counter[bytes]:
    # The queue owns a retired page and its remaining references until
    # reclamation finishes. A reappearing page resumes ownership instead.
    retiring = previous - current
    stats["pages_retired"] = stats.get("pages_retired", 0) + len(retiring)
    stats["pages_revived"] = 0
    db.executemany("INSERT INTO retired VALUES(?,0)", ((h,) for h in retiring))
    counts: Counter[bytes] = Counter()
    added = current - previous
    # The write transaction keeps an empty queue empty throughout this loop.
    can_revive = bool(added) and db.execute("SELECT 1 FROM retired LIMIT 1").fetchone() is not None
    root = parts.directory
    for i in range(PAGE_COUNT):
        digest = root[32 * i : 32 * i + 32]
        if digest not in added:
            continue
        added.remove(digest)
        row = None
        if can_revive:
            row = db.execute("DELETE FROM retired WHERE digest=? RETURNING released", (digest,)).fetchone()
        if row is not None:
            stats["pages_revived"] += 1
            # Only the prefix already released needs fresh references.
            body = read_page(db, digest)[: row[0] * ENTRY.size]
        else:
            body = parts.page(i)
            db.execute("INSERT INTO pages VALUES(?,?)", (digest, body))
        counts.update(value for _, value in ENTRY.iter_unpack(body))
    return counts


def begin_write(db: sqlite3.Connection) -> None:
    # A pinned snapshot can prevent SQLite from recycling the WAL.
    # Retry a checkpoint outside the write transaction, then enforce
    # admission under the lock in case another writer got there first.
    path = db.execute("PRAGMA database_list").fetchone()[2]
    wal = Path(path + "-wal")
    if path and wal.exists() and wal.stat().st_size > WAL_BUDGET:
        db.execute("PRAGMA busy_timeout=100")
        try:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        finally:
            db.execute("PRAGMA busy_timeout=1000")
    db.execute("BEGIN IMMEDIATE")
    if path and wal.exists() and wal.stat().st_size > WAL_BUDGET:
        raise Miss("change store awaiting checkpoint")


def reclaim(db: sqlite3.Connection) -> tuple[int, int]:
    # Commit cleanup independently so it makes progress even if admission
    # of the next generation hits the physical page limit and rolls back.
    with db:
        begin_write(db)
        backlog = db.execute("SELECT COUNT(*) FROM retired").fetchone()[0]
        scale = min(8, 1 + backlog // 512)
        queued = db.execute(
            "SELECT digest,released FROM retired ORDER BY rowid LIMIT ?", (RECLAIM_PAGES * scale,)
        ).fetchall()
        counts: Counter[bytes] = Counter()
        finished = 0
        budget = RECLAIM_REFS * scale
        for digest, released in queued:
            page = read_page(db, digest)
            size = len(page) // ENTRY.size
            if not 0 <= released < size:
                raise Damage("invalid retirement cursor")
            stop = min(size, released + budget)
            chunk = page[released * ENTRY.size : stop * ENTRY.size]
            counts.subtract(value for _, value in ENTRY.iter_unpack(chunk))
            if stop == size:
                finished += 1
                db.execute("DELETE FROM retired WHERE digest=?", (digest,))
                db.execute("DELETE FROM pages WHERE digest=?", (digest,))
            else:
                db.execute("UPDATE retired SET released=? WHERE digest=?", (stop, digest))
            budget -= stop - released
            if not budget:
                break
        update_objects(db, None, counts)
    return finished, RECLAIM_REFS * scale - budget


def stored_body(body: bytes) -> bytes:
    # Preserve native frames for direct candidate reads. Small keys and
    # hashes cost more to deflate individually than the space they save.
    if body.startswith(b"HLZ4"):
        return body
    if len(body) <= 256:
        return b"\x00R" + body
    return zlib.compress(body, 1)


def initial_objects(
    db: sqlite3.Connection, parts: Sections, counts: Counter[bytes], compressed: dict[bytes, bytes]
) -> int:
    # Under the write lock an empty store has no existing objects to
    # probe. Stream the already encoded values in digest order. Each
    # digest owns one body even when several keys contributed its count.
    def rows() -> Iterator[tuple[bytes, bytes]]:
        for digest in sorted(counts):
            stored = compressed.pop(digest, None) or stored_body(parts.body(digest))
            if len(stored) > MAX_DATABASE:
                raise Miss("section exceeds store capacity")
            yield digest, stored

    # Amortize SQLite calls while keeping only a small batch of
    # encoded bodies in Python at a time.
    for batch in batched(rows(), 32, strict=False):
        marks = ",".join("(?,?)" for _ in batch)
        db.execute(f"INSERT INTO objects VALUES {marks}", tuple(chain.from_iterable(batch)))
    # The empty store now contains exactly these objects. Seed the
    # common single reference from the digest index without sorting
    # the whole set again, then correct only shared bodies.
    db.execute("INSERT INTO refs SELECT digest,1 FROM objects ORDER BY digest")
    db.executemany("UPDATE refs SET n=? WHERE digest=?", ((n, key) for key, n in counts.items() if n != 1))
    return len(counts)


def update_objects(db: sqlite3.Connection, parts: Sections | None, counts: Counter[bytes]) -> int:
    if isinstance(parts, Overlay):
        # The verified parent still owns every inherited value. Increment
        # those references together without probing neighboring objects.
        groups: dict[int, list[bytes]] = {}
        for digest, change in counts.items():
            if digest not in parts.replacements:
                groups.setdefault(change, []).append(digest)
        for change, digests in groups.items():
            for batch in batched(sorted(digests), 500, strict=False):
                marks = ",".join("?" for _ in batch)
                updated = db.execute(f"UPDATE refs SET n=n+? WHERE digest IN ({marks})", (change, *batch))
                if updated.rowcount != len(batch):
                    raise Damage("missing inherited reference")
        counts = Counter({k: counts[k] for k in parts.replacements if k in counts})
    written = 0
    for digest, change in counts.items():
        if not change:
            continue
        row = db.execute("SELECT n FROM refs WHERE digest=?", (digest,)).fetchone()
        total = (row[0] if row else 0) + change
        if total < 0:
            raise Damage("invalid section reference count")
        if not row:
            if parts is None:
                raise Damage("missing reference count")
            body = parts.body(digest)
            # Answer frames are already packed in parallel. Hash the
            # same bytes on read, before native decoding.
            stored = stored_body(body)
            if len(stored) > MAX_DATABASE:
                raise Miss("section exceeds store capacity")
            db.execute("INSERT INTO objects VALUES(?,?)", (digest, stored))
            db.execute("INSERT INTO refs VALUES(?,?)", (digest, total))
            written += 1
        elif total:
            db.execute("UPDATE refs SET n=? WHERE digest=?", (total, digest))
        else:
            db.execute("DELETE FROM refs WHERE digest=?", (digest,))
            db.execute("DELETE FROM objects WHERE digest=?", (digest,))
    return written


def prune(
    db: sqlite3.Connection, checkout: str, identity: str, stats: dict[str, int], protected: str, bound: bool
) -> None:
    with db:
        begin_write(db)
        pages = root_pages(db)
        previous = set().union(*pages.values())
        before = db.total_changes
        db.execute(
            "DELETE FROM roots WHERE checkout IN (SELECT checkout FROM roots GROUP BY checkout HAVING MAX(created)<unixepoch()-?)",
            (IDLE_SECONDS,),
        )
        for (other,) in db.execute("SELECT DISTINCT checkout FROM roots").fetchall():
            if other != checkout and Path(other).is_absolute() and not Path(other).is_dir():
                db.execute("DELETE FROM roots WHERE checkout=?", (other,))
        if bound:
            db.execute(
                "DELETE FROM roots WHERE id IN (SELECT id FROM roots WHERE checkout=? AND identity!=? ORDER BY identity=? DESC,id DESC LIMIT -1 OFFSET ?)",
                (checkout, identity, protected, KEEP - 1),
            )
        # No row left: no page can have departed.
        if db.total_changes != before:
            stats["pages_retired"] += retire_departed(db, previous, still_named(db, pages))


def headroom(db: sqlite3.Connection) -> int:
    available = db.execute("PRAGMA max_page_count").fetchone()[0] - db.execute("PRAGMA page_count").fetchone()[0]
    available += db.execute("PRAGMA freelist_count").fetchone()[0]
    return available * db.execute("PRAGMA page_size").fetchone()[0]


def sized_bodies(parts: Sections, values: set[bytes], first: bool) -> Iterator[tuple[bytes, int, bytes]]:
    # Keep native and SQLite reads on this thread. Only deflate independent
    # bytes in workers, in bounded batches to amortize scheduling.
    threads = min(4, int(os.environ.get("HOGLINT_THREADS") or 4) or 4) if first else 1
    if threads <= 1 or len(values) < 1024:
        for value in values:
            body = parts.body(value)
            yield value, len(body), stored_body(body)
        return

    def batches() -> Iterator[list[tuple[bytes, bytes]]]:
        batch: list[tuple[bytes, bytes]] = []
        size = 0
        for value in values:
            body = parts.body(value)
            size += len(body)
            batch.append((value, body))
            if size >= 512_000 or len(batch) >= 512:
                yield batch
                size = 0
                batch = []
        if batch:
            yield batch

    def encode(batch: list[tuple[bytes, bytes]]) -> list[tuple[bytes, int, bytes]]:
        return [(value, len(body), stored_body(body)) for value, body in batch]

    with ThreadPoolExecutor(threads) as pool:
        yield from chain.from_iterable(pool.map(encode, batches(), buffersize=threads * 2))


def incoming(db: sqlite3.Connection, parts: Sections, compressed: dict[bytes, bytes]) -> int:
    # Count the root, new directory pages and only objects that need
    # storage. SQLite may split B-trees or allocate overflow pages.
    live = retained(db)
    root = parts.directory
    size = len(root) + 16384
    values: set[bytes] = set()
    for i in range(PAGE_COUNT):
        digest = root[32 * i : 32 * i + 32]
        if digest == EMPTY or digest in live:
            continue
        page = parts.page(i)
        size += len(page) + 4096
        if not isinstance(parts, Overlay):
            values.update(value for _, value in ENTRY.iter_unpack(page))
    if isinstance(parts, Overlay):
        values = parts.replacements.copy()
    # Probe existing references in batches. Most entries belong to
    # unchanged neighbors sharing a bucket with one changed answer.
    if db.execute("SELECT 1 FROM refs LIMIT 1").fetchone():
        for batch in batched(tuple(values), 500, strict=False):
            marks = ",".join("?" for _ in batch)
            values.difference_update(
                row[0] for row in db.execute(f"SELECT digest FROM refs WHERE digest IN ({marks})", batch)
            )
    # The first root writes every body just sized. Keep only the costly
    # deflated values until admission, with bounded scratch space even
    # when the incoming root is too large to fit.
    remaining = 64_000_000 if not live and not isinstance(parts, Overlay) else 0
    for value, raw_size, stored in sized_bodies(parts, values, bool(remaining)):
        length = len(stored)
        if length <= remaining and raw_size > 256 and not stored.startswith(b"HLZ4"):
            compressed[value] = stored
            remaining -= length
        if length > MAX_DATABASE:
            raise Miss("section exceeds store capacity")
        size += 512 + length
    return size + size // 8


def reserve(
    db: sqlite3.Connection,
    parts: Sections,
    protected: str,
    stats: dict[str, int],
    compressed: dict[bytes, bytes],
    *,
    force: bool = False,
) -> None:
    # Check before admission even for a large change on a quiet store.
    room = headroom(db)
    need = incoming(db, parts, compressed)
    if not db.execute("SELECT 1 FROM roots UNION ALL SELECT 1 FROM retired LIMIT 1").fetchone():
        if need > room:
            raise Miss("first root exceeds store capacity")
        return
    stats["reserve_bytes"] = need
    stats["room_before"] = room
    if force:
        need = max(need, room + 1)
    for _ in range(8):
        if headroom(db) >= need:
            break
        if not db.execute("SELECT 1 FROM retired LIMIT 1").fetchone():
            with db:
                begin_write(db)
                previous = retained(db)
                removed = db.execute(
                    "DELETE FROM roots WHERE id=(SELECT MIN(id) FROM roots WHERE identity!=?)", (protected,)
                )
                if not removed.rowcount:
                    break
                stats["pages_retired"] += retire_departed(db, previous)
                stats["pressure_evictions"] += 1
        pages, refs = reclaim(db)
        stats["pages_reclaimed"] += pages
        stats["refs_released"] += refs


def publish(
    db: sqlite3.Connection,
    identity: str,
    parts: Sections,
    checkout: str,
    *,
    rebuild: bool = False,
    protected: str = "",
    stats: dict[str, int] | None = None,
    bound: bool = True,
) -> int:
    """Admits `parts` as the root `identity` of `checkout`. A checkout keeps its `KEEP` newest
    roots; with `bound` off it keeps them all, and only byte pressure, an idle or deleted checkout
    and a rebuild remove one."""
    if stats is None:
        stats = {}
    compressed: dict[bytes, bytes] = {}
    if isinstance(parts, Overlay):
        parts.verify(db, protected)
    stats["pressure_evictions"] = 0
    stats["pages_retired"] = 0
    if rebuild:
        stats["pages_reclaimed"] = stats["refs_released"] = 0
    else:
        stats["pages_reclaimed"], stats["refs_released"] = reclaim(db)
        prune(db, checkout, identity, stats, protected, bound)
        if not protected:
            newest = db.execute(
                "SELECT identity FROM roots WHERE checkout=? ORDER BY id DESC LIMIT 1", (checkout,)
            ).fetchone()
            protected = newest[0] if newest else ""
        reserve(db, parts, protected, stats, compressed)
    try:
        return admit(db, identity, parts, checkout, rebuild, stats, protected, compressed, bound)
    except sqlite3.OperationalError as error:
        if rebuild or getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_FULL:
            raise
        if not db.execute(
            "SELECT 1 FROM roots WHERE identity!=? UNION ALL SELECT 1 FROM retired LIMIT 1", (protected,)
        ).fetchone():
            raise Miss("no space to reclaim") from error
        # The estimate can miss a B-tree split. Reclaim before a
        # single retry, preserving the root used to compute this delta.
        reserve(db, parts, protected, stats, {}, force=True)
        return admit(db, identity, parts, checkout, rebuild, stats, protected, compressed, bound)


def admit(
    db: sqlite3.Connection,
    identity: str,
    parts: Sections,
    checkout: str,
    rebuild: bool,
    stats: dict[str, int],
    protected: str,
    compressed: dict[bytes, bytes],
    bound: bool,
) -> int:
    # Enforce retention here too if another writer committed in the gap.
    with db:
        begin_write(db)
        if isinstance(parts, Overlay):
            parts.verify(db, protected)
        if rebuild:
            for table in ("roots", "retired", "pages", "refs", "objects"):
                db.execute(f"DELETE FROM {table}")
        pages = root_pages(db)
        previous = set().union(*pages.values())
        db.execute("DELETE FROM roots WHERE checkout=? AND identity=?", (checkout, identity))
        if bound:
            db.execute(
                "DELETE FROM roots WHERE id IN (SELECT id FROM roots WHERE checkout=? ORDER BY identity=? DESC,id DESC LIMIT -1 OFFSET ?)",
                (checkout, protected, KEEP - 1),
            )
        root = parts.directory
        digest = sha256(identity.encode() + root).digest()
        current = still_named(db, pages) | set(directory(identity, root, digest))
        current.discard(EMPTY)
        counts = update_pages(db, parts, previous, current, stats)
        if not previous and not db.execute("SELECT 1 FROM refs UNION ALL SELECT 1 FROM objects LIMIT 1").fetchone():
            written = initial_objects(db, parts, counts, compressed)
            stats["streamed_objects"] = written
        else:
            written = update_objects(db, parts, counts)
        db.execute(
            "INSERT INTO roots(checkout,identity,body,digest) VALUES(?,?,?,?)", (checkout, identity, root, digest)
        )
        stats["pages_queued"] = db.execute("SELECT COUNT(*) FROM retired").fetchone()[0]
        return written


# ── roots that leave outside a publication ──────────────────────────


def root_body(db: sqlite3.Connection, identity: str) -> bytes | None:
    """The directory of the newest root with `identity`, as `Reader` picks it."""
    row = db.execute("SELECT body FROM roots WHERE identity=? ORDER BY id DESC LIMIT 1", (identity,)).fetchone()
    return row[0] if row is not None else None


def root_digest(body: bytes) -> bytes:
    return sha256(body).digest()


def alias_root(db: sqlite3.Connection, source: str, checkout: str, identity: str) -> bytes:
    """Gives the root `source` names a second row under the index identity, and returns the
    pairing digest. Pages are shared: `retained` keeps them while either row exists, and no
    object reference changes. The row it replaces, the index's last patched root, may name
    pages no other root does. The digest binds the body to its identity (`directory`)."""
    with db:
        begin_write(db)
        body = root_body(db, source)
        if body is None:
            raise LookupError(f"no root {source}")
        previous = retained(db)
        db.execute("DELETE FROM roots WHERE checkout=? AND identity=?", (checkout, identity))
        db.execute(
            "INSERT INTO roots(checkout,identity,body,digest) VALUES(?,?,?,?)",
            (checkout, identity, body, sha256(identity.encode() + body).digest()),
        )
        retire_departed(db, previous)
    return root_digest(body)


def drop_roots_before(db: sqlite3.Connection, identities: list[str], cutoff: int) -> None:
    """Deletes the rows of `identities` written before `cutoff`, in one write transaction, and
    queues the pages no other root names for reclaim."""
    with db:
        begin_write(db)
        previous = retained(db)
        db.executemany(
            "DELETE FROM roots WHERE identity=? AND created<?", [(identity, cutoff) for identity in identities]
        )
        retire_departed(db, previous)
