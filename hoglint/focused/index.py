"""The focused index of one repository (docs/research/focused-design.md section 2).

Two stores under the cache root, read by every worktree of the machine:

- the change store's root (`changes/v1.sqlite`) under a fixed identity, one row per key. It holds
  every file's link answer, as a root of the change core does. The rows of a clone's keys are not
  bounded by count: each lives until the sidecar drops its index, or byte pressure evicts it;
- a sidecar (`focused/v2.sqlite`) with what a staged-line verdict reads besides the link: the blob
  map of the rolled tree, per-file judged results (the newest two blobs of each path), per-file
  ledger counts, per-file group-pair edge counts of the cycle rules and the pack lookups. The
  lazy parts let a check read only the views it needs: each module's hand-outs, by module and by
  the modules they hand out from, and the symbol page (docs/research/focused-design.md "Cut A2").

`focused/` is a store of its own (`STORES` in hoglint/ledger/cache.py): the cache root's prune
skips it, and a first run drops the indexes no check patched for `IDLE_SECONDS`. It also holds
one lock file per clone, so only one first run of a clone builds an index at a time (`BuildLock`).

The rolled tree is a blob map, not a git tree: the last patched snapshot's source files. A patch
replaces the files the commit and the refresh touched; every other file keeps its blob.
"""

from __future__ import annotations

import json
import time
import zlib
import sqlite3
from collections.abc import Iterable, Iterator, Mapping
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, field
from functools import cached_property
from hashlib import sha256
from pathlib import Path
from typing import Any

from hoglint.config.schema import TEXT_KEYS, without_sources
from hoglint.core.modules import longest_prefix
from hoglint.file_lock import FileLock
from hoglint.ledger.cache import CHANGE_STORE, FOCUSED, cache_root, digest_of
from hoglint.ledger.file import LineKey
from hoglint.ledger.listing import LINK_MODE, SOURCE_SUFFIXES, SUBMODULE_MODE, TreeListing, git
from hoglint.native.answer_store import Miss, connect, corrupt, discard, drop_roots_before, set_up

# Part of every index key: an index of another version is never found, so the next check builds a
# new one (v2: per-file hand-outs and group pairs; v3: the digests of the pack symbol facts' inputs;
# v4: the settings loader calls read, in the symbol context and the settings digest; v5: the
# settings that name a model, in both; v6: per file, the ledger lines that a pack's edge counts;
# v7: a checksum per plain row).
VERSION = "focused-v7"
# The number moves with the tables: `CREATE TABLE IF NOT EXISTS` leaves an older file's as they are.
SIDECAR = Path(FOCUSED) / "v2.sqlite"
NULL_OID = "0" * 40
REGULAR_MODE = "100644"
# Per path, the judged results of this many blobs stay: the newest, and the one a retry after a
# blocked commit still needs as HEAD's.
KEPT_BLOBS = 2
# `crc`: the checksum of the row's other cells (`summed`). The bodies of `blobs` and `lookups` carry
# zlib's own, the parts of `lazy` a digest, and no damaged cell of `meta` serves a wrong row.
SCHEMA = """
CREATE TABLE IF NOT EXISTS failures(key TEXT PRIMARY KEY, reason TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS meta(
    key TEXT PRIMARY KEY, root BLOB NOT NULL, digest TEXT NOT NULL, inputs TEXT NOT NULL,
    created INTEGER NOT NULL, patched INTEGER NOT NULL, patches INTEGER NOT NULL, reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS blobs(key TEXT PRIMARY KEY, body BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS files(
    key TEXT NOT NULL, path TEXT NOT NULL, blob TEXT NOT NULL, written INTEGER NOT NULL, body BLOB NOT NULL,
    crc INTEGER NOT NULL, PRIMARY KEY(key, path, blob)
);
CREATE TABLE IF NOT EXISTS counts(
    key TEXT NOT NULL, line TEXT NOT NULL, path TEXT NOT NULL, n INTEGER NOT NULL, crc INTEGER NOT NULL,
    PRIMARY KEY(key, line, path)
);
CREATE INDEX IF NOT EXISTS counts_by_path ON counts(key, path);
CREATE TABLE IF NOT EXISTS pairs(
    key TEXT NOT NULL, rule TEXT NOT NULL, path TEXT NOT NULL, src TEXT NOT NULL, dst TEXT NOT NULL,
    core INTEGER NOT NULL, pack INTEGER NOT NULL, crc INTEGER NOT NULL, PRIMARY KEY(key, rule, path, src, dst)
);
CREATE INDEX IF NOT EXISTS pairs_by_path ON pairs(key, path);
CREATE TABLE IF NOT EXISTS lookups(key TEXT NOT NULL, name TEXT NOT NULL, body BLOB NOT NULL, PRIMARY KEY(key, name));
CREATE TABLE IF NOT EXISTS lazy(
    key TEXT PRIMARY KEY, root BLOB NOT NULL, kinds TEXT NOT NULL, page BLOB NOT NULL, owners BLOB NOT NULL,
    links BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS handouts(
    key TEXT NOT NULL, module TEXT NOT NULL, body TEXT NOT NULL, crc INTEGER NOT NULL, PRIMARY KEY(key, module)
);
CREATE TABLE IF NOT EXISTS offers(
    key TEXT NOT NULL, origin TEXT NOT NULL, module TEXT NOT NULL, crc INTEGER NOT NULL,
    PRIMARY KEY(key, origin, module)
);
"""
# How long a write that runs after the verdict waits for the sidecar's write lock: a patch and a
# failure record. Another worktree's first run holds that lock while it writes its whole index,
# and every second of waiting is a second the user's `git commit` waits. A lost write costs
# little: a lost patch leaves the commit's files for the next check to link again.
AFTER_VERDICT_TIMEOUT = 0.2
# How long a first run that found no room in a store keeps later checks of its key on the full
# check: until a prune makes room, a retry on every check would pay the first run each time.
BUILD_BACKOFF = 3600
# The cache root's prune skips this store (`STORES`), so a first run drops the indexes that no
# check patched for this long, as the root's prune drops files by the same age.
IDLE_SECONDS = 30 * 86400
# A first run rebuilds an index this old: the files that changed since it was built, which a
# check reads at stale blobs or refreshes, grow with every day of commits.
MAX_AGE_SECONDS = 7 * 86400
# Every table that holds rows of one index, by its `key` column.
KEYED_TABLES = ("meta", "blobs", "files", "counts", "pairs", "lookups", "lazy", "handouts", "offers")
# The tables of the lazy parts: they pair with the change-store root `lazy.root` names.
LAZY_TABLES = ("lazy", "handouts", "offers")
# What a stored value that does not decode, that decodes to another shape, or whose checksum does
# not hold raises.
UNDECODABLE = (zlib.error, ValueError, TypeError)


class IndexDeleted(Miss):
    """The sidecar held damage, so it is deleted, and the commit gets a first run."""


def is_source(path: str) -> bool:
    return path.endswith(SOURCE_SUFFIXES)


def repository_of(repo: Path) -> str:
    """The git common directory: every linked worktree of one clone shares it."""
    found = git(repo, "rev-parse", "--git-common-dir").strip()
    path = Path(found)
    if not path.is_absolute():
        path = repo / path
    return str(path.resolve())


def encode(value: object) -> bytes:
    return zlib.compress(json.dumps(value, separators=(",", ":"), sort_keys=True).encode(), 1)


def typed(value: Any, kind: type) -> Any:
    if not isinstance(value, kind):
        raise TypeError(f"the index holds a {type(value).__name__} where it stores a {kind.__name__}")
    return value


def decode(body: bytes, kind: type = dict) -> Any:
    return typed(json.loads(zlib.decompress(body)), kind)


def checksum(cells: tuple[Any, ...]) -> int:
    return zlib.crc32("\0".join(map(str, cells)).encode())


def summed(*cells: str | int | bytes) -> tuple[Any, ...]:
    """A plain row as the index stores it: `cells`, then their checksum. SQLite does not see a cell
    that changed in place, and a changed count or path would decide a verdict."""
    return (*cells, checksum(cells))


def whole_row(*row: Any) -> None:
    """Raises when the last cell of a stored row is not the checksum of the others. The key cells
    are the ones the query asked for: a damaged index of SQLite's can give another row."""
    if checksum(row[:-1]) != row[-1]:
        raise ValueError("a row of the index whose checksum does not hold")


def unreadable(error: sqlite3.DatabaseError) -> bool:
    """Whether SQLite calls the store corrupt, or a text cell is not UTF-8: Python's own error for
    that carries no SQLite error code."""
    return corrupt(error) or (isinstance(error, sqlite3.OperationalError) and not hasattr(error, "sqlite_errorcode"))


def line_text(key: LineKey) -> str:
    rule, parts = key
    return json.dumps([rule, list(parts)], separators=(",", ":"))


def line_key(text: str) -> LineKey:
    rule, parts = json.loads(text)
    return rule, tuple(parts)


def blob_digest(blobs: Mapping[str, str]) -> str:
    """The rolled tree's name: a digest of its source blob map."""
    return sha256(json.dumps(sorted(blobs.items()), separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class IndexKey:
    """One index per repository, analysis settings and policy (section 2.1). `analysis` is the
    pack memo's config text (`NativeGraphSource.memo_config`), which holds no rule section;
    `policy` is `index_policy` of the expanded config and its policy data files."""

    repository: str
    engine: str
    framework: str
    analysis: str
    python: str
    policy: str

    # Each sidecar query of the key reads its digest, and `analysis` holds the whole memo config.
    @cached_property
    def digest(self) -> str:
        parts = [VERSION, self.repository, self.engine, self.framework, self.analysis, self.python, self.policy]
        return sha256("\0".join(parts).encode()).hexdigest()

    @cached_property
    def identity(self) -> str:
        """The change-store identity of the index root."""
        return f"{VERSION}|{self.digest}"

    @property
    def short(self) -> str:
        return self.digest[:12]


def index_policy(expanded: Mapping[str, Any], files: Mapping[str, str]) -> str:
    """The policy part of the index key: a digest of the whole expanded config but each rule's
    words (`TEXT_KEYS`), and of `files`, the digest of each policy data file by its path. Every
    other key can move stored rows, so a policy that differs in one keeps an index of its own:
    worktrees on different policies then each keep theirs, where one shared index would be
    rebuilt at every switch between them. A key the list leaves out is hashed, so a new key costs
    a first run, never a stale row. The config names a data file, such as a rule's `classify`
    file, by its path only, while its rows follow the file's bytes."""
    policy = dict(without_sources(dict(expanded)))
    rules = policy.get("rules")
    if isinstance(rules, dict):
        policy["rules"] = {
            name: {key: value for key, value in table.items() if key not in TEXT_KEYS}
            if isinstance(table, dict)
            else table
            for name, table in rules.items()
        }
    return digest_of({"config": policy, "files": dict(files)})


@dataclass
class FileResults:
    """What the last judgment of one file at one blob gave: rows per rule, counted rows per ledger
    line, obligations `(rule, key, reason, mark)` and config-conflict problems. `handouts` holds
    the hand-outs of the file's module, `[target module, target name]` per handed import
    (`Link.hand_out_records`); `pairs` the file's edges per cycle rule and group pair,
    `[rule, src, dst, core edges, pack edges]` (hoglint/focused/relations.py); `pack_lines` the
    ledger lines of `counts` that an edge a pack made counts, as the last first run saw them."""

    blob: str
    rows: dict[str, int] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    obligations: list[list[str]] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    handouts: list[list[str]] = field(default_factory=list)
    pairs: list[list[Any]] = field(default_factory=list)
    pack_lines: list[str] = field(default_factory=list)

    def body(self) -> bytes:
        return encode(
            [self.rows, self.counts, self.obligations, self.conflicts, self.handouts, self.pairs, self.pack_lines]
        )

    @staticmethod
    def of(blob: str, body: bytes) -> FileResults:
        rows, counts, obligations, conflicts, handouts, pairs, pack_lines = decode(body, list)
        return FileResults(blob, rows, counts, obligations, conflicts, handouts, pairs, pack_lines)


@dataclass(frozen=True)
class IndexMeta:
    """`root` is the sha256 of the change-store root's directory this sidecar pairs with; a patch
    that moved one and not the other leaves them apart, and the next check rebuilds. `inputs`
    are the link inputs of the first run, `created` its time. The table's other columns say how
    the index came to be, for a reader of the store; no check reads them."""

    root: bytes
    inputs: dict[str, Any]
    created: int


@dataclass(frozen=True)
class LazyData:
    """The lazy parts of an index that pair with its root: the symbol page and its companions
    (`symbols::page`, opaque here). The hand-outs are read through `HandOutStore`."""

    page: bytes
    owners: bytes
    links: bytes


@dataclass(frozen=True)
class LazyPatch:
    """What a check writes of the lazy parts. `page` or `links` None keeps the stored one.
    `records`: (module, its hand-outs as (target module, target name) pairs, or None for none), of
    every module with hand-outs when `full`, else of the modules the check linked."""

    kinds: str
    page: bytes | None
    owners: bytes
    links: bytes | None
    records: list[tuple[str, list[tuple[str, str]] | None]]
    full: bool


class HandOutStore:
    """The index's hand-outs of the modules a check has not installed, as `Link.focus_files`
    asks for them: `handed(module)`, the names a module's handed imports target, and
    `offering(origins)`, the modules that hand out from one of `origins`."""

    def __init__(self, index: FocusedIndex, key: IndexKey) -> None:
        self.index = index
        self.key = key
        self.asked = 0

    def handed(self, module: str) -> list[str]:
        self.asked += 1
        with self.index.reads() as db:
            asked = (self.key.digest, module)
            row = db.execute("SELECT body,crc FROM handouts WHERE key=? AND module=?", asked).fetchone()
            if row is None:
                return []
            whole_row(*asked, *row)
            return [name for _, name in json.loads(row[0])]

    def offering(self, origins: list[str]) -> list[str]:
        self.asked += 1
        out: set[str] = set()
        with self.index.reads() as db:
            for origin in origins:
                asked = (self.key.digest, origin)
                for module, crc in db.execute("SELECT module,crc FROM offers WHERE key=? AND origin=?", asked):
                    whole_row(*asked, module, crc)
                    out.add(module)
        return sorted(out)


class BuildLock(FileLock):
    """One first run per clone on this machine, whatever its index key: a `FileLock` on a file
    next to the sidecar, as `WarmLock` (hoglint/hook.py) holds one per warm. Worktrees of one
    clone on two policies have two keys, and two first runs at once would each hold a first run's
    memory and race for the change store's write lock, so the second runs the full check instead.
    The files stay: each is empty, and one a first run holds must keep its inode."""

    def __init__(self, directory: Path, key: IndexKey) -> None:
        clone = sha256(key.repository.encode()).hexdigest()
        super().__init__(directory / f"build-{clone}.lock")


class FocusedIndex:
    """The sidecar. Every write is one transaction; a patch writes only when the sidecar still
    pairs with the parent root it was computed from (compare and swap)."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or cache_root() / SIDECAR
        # The change store under the same cache root, which holds each index's root.
        self.changes = self.path.parent.parent / CHANGE_STORE
        # Inside `reading`: the one connection its reads share, opened at the first read.
        self.holding: ExitStack | None = None
        self.held: sqlite3.Connection | None = None

    @contextmanager
    def whole(self) -> Iterator[None]:
        """Around the sidecar's own statements: a sidecar SQLite cannot read is deleted with its
        WAL, as the change store discards its own. The index is a cache, so a first run builds a
        new one, where a malformed one would fail every check, and every first run's build too."""
        try:
            yield
        except sqlite3.DatabaseError as error:
            if not unreadable(error):
                raise
            raise self.deleted() from error

    def deleted(self) -> IndexDeleted:
        discard(self.path)
        return IndexDeleted("the index store was corrupt, so it was deleted")

    @contextmanager
    def connect(self, timeout: float = 5) -> Iterator[sqlite3.Connection]:
        """A connection to the sidecar."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=timeout)) as db:

            def set_up_sidecar() -> None:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript(SCHEMA)

            with self.whole():
                set_up(set_up_sidecar, timeout)
            yield db

    @contextmanager
    def reading(self) -> Iterator[None]:
        """The reads inside share one connection, opened at the first of them and closed on the
        way out, where each read would open, set up and close one. They share one transaction too,
        so they all see the index as the first of them did: another check's patch between two reads
        would else pair one tree's blob map with another tree's rows. Writes keep their own
        connections."""
        self.holding = ExitStack()
        try:
            yield
        finally:
            holding, self.holding, self.held = self.holding, None, None
            holding.close()

    @contextmanager
    def reads(self) -> Iterator[sqlite3.Connection]:
        """A connection for one read: the shared one inside `reading`, else a fresh one. Each read
        decodes its values inside, because one that does not decode is damage too."""
        try:
            if self.holding is None:
                with self.connect() as db, self.whole():
                    yield db
                return
            if self.held is None:
                self.held = self.holding.enter_context(self.connect())
                self.held.execute("BEGIN")
            with self.whole():
                yield self.held
        except UNDECODABLE as error:
            raise self.deleted() from error

    def meta(self, key: IndexKey) -> IndexMeta | None:
        with self.reads() as db:
            row = db.execute("SELECT root,inputs,created FROM meta WHERE key=?", (key.digest,)).fetchone()
            if row is None:
                return None
            root, inputs, created = row
            return IndexMeta(typed(root, bytes), typed(json.loads(inputs), dict), typed(created, int))

    def record_failure(self, key: IndexKey, reason: str) -> None:
        """A first run that found no room for the index: later checks of the key hand off to the
        full check for `BUILD_BACKOFF` seconds instead of paying a first run each time."""
        with self.connect(AFTER_VERDICT_TIMEOUT) as db, db:
            db.execute("INSERT OR REPLACE INTO failures VALUES(?,?,?)", (key.digest, reason, time.time()))

    def recent_failure(self, key: IndexKey) -> str:
        """The reason of the key's last recorded failure within `BUILD_BACKOFF` seconds, else ""."""
        with self.reads() as db:
            row = db.execute("SELECT reason, at FROM failures WHERE key=?", (key.digest,)).fetchone()
            if row is None or time.time() - typed(row[1], float) > BUILD_BACKOFF:
                return ""
            return typed(row[0], str)

    def blobs(self, key: IndexKey) -> dict[str, str]:
        with self.reads() as db:
            row = db.execute("SELECT body FROM blobs WHERE key=?", (key.digest,)).fetchone()
            return decode(row[0]) if row is not None else {}

    def results(self, key: IndexKey, paths: Iterable[str]) -> dict[str, list[FileResults]]:
        """Each path's stored results, newest first."""
        out: dict[str, list[FileResults]] = {}
        with self.reads() as db:
            for path in sorted(set(paths)):
                asked = (key.digest, path)
                rows = db.execute(
                    "SELECT blob,written,body,crc FROM files WHERE key=? AND path=? ORDER BY written DESC", asked
                ).fetchall()
                for row in rows:
                    whole_row(*asked, *row)
                out[path] = [FileResults.of(blob, body) for blob, _, body, _ in rows]
        return out

    def counts(self, key: IndexKey, lines: Iterable[str]) -> dict[str, dict[str, int]]:
        """line -> path -> counted rows, for the ledger lines asked."""
        out: dict[str, dict[str, int]] = {}
        with self.reads() as db:
            for line in sorted(set(lines)):
                asked = (key.digest, line)
                for path, n, crc in db.execute("SELECT path,n,crc FROM counts WHERE key=? AND line=?", asked):
                    whole_row(*asked, path, n, crc)
                    out.setdefault(line, {})[path] = n
        return out

    def rule_counts(self, key: IndexKey, rule: str) -> dict[str, dict[str, int]]:
        """line -> path -> counted rows, for every ledger line of `rule`."""
        # Every line text of the rule starts with this prefix, and a following character sorts
        # below U+FFFF, so the range reads the primary key's index.
        prefix = "[" + json.dumps(rule) + ","
        out: dict[str, dict[str, int]] = {}
        with self.reads() as db:
            for line, path, n, crc in db.execute(
                "SELECT line,path,n,crc FROM counts WHERE key=? AND line>=? AND line<?",
                (key.digest, prefix, prefix + "￿"),
            ):
                whole_row(key.digest, line, path, n, crc)
                out.setdefault(line, {})[path] = n
        return out

    def pairs(self, key: IndexKey) -> list[tuple[str, str, str, str, int, int]]:
        """(rule, path, src, dst, core edges, pack edges) of every file's group pairs."""
        out = []
        with self.reads() as db:
            for row in db.execute("SELECT rule,path,src,dst,core,pack,crc FROM pairs WHERE key=?", (key.digest,)):
                whole_row(key.digest, *row)
                out.append(row[:-1])
        return out

    def lookup(self, key: IndexKey, name: str) -> Any | None:
        with self.reads() as db:
            row = db.execute("SELECT body FROM lookups WHERE key=? AND name=?", (key.digest, name)).fetchone()
            return decode(row[0]) if row is not None else None

    def lazy(self, key: IndexKey, root: bytes, kinds: str) -> LazyData | None:
        """The lazy parts, when they pair with the root `root` and the kinds digest `kinds`."""
        with self.reads() as db:
            row = db.execute("SELECT root,kinds,page,owners,links FROM lazy WHERE key=?", (key.digest,)).fetchone()
        if row is None or row[0] != root or row[1] != kinds:
            return None
        return LazyData(row[2], row[3], row[4])

    def hand_outs(self, key: IndexKey) -> HandOutStore:
        return HandOutStore(self, key)

    def build_lock(self, key: IndexKey) -> BuildLock:
        return BuildLock(self.path.parent, key)

    def build(
        self,
        key: IndexKey,
        root: bytes,
        blobs: Mapping[str, str],
        inputs: dict[str, Any],
        results: Mapping[str, FileResults],
        lookups: Mapping[str, Any],
        reason: str,
    ) -> None:
        """Replaces the index of `key` with a first run's, and drops the indexes no check
        patched within `IDLE_SECONDS`, with their change-store roots, and the failures past their
        backoff."""
        now = int(time.time())
        with self.connect() as db, self.whole(), db:
            idle = [row[0] for row in db.execute("SELECT key FROM meta WHERE patched<?", (now - IDLE_SECONDS,))]
            for table in KEYED_TABLES:
                db.executemany(f"DELETE FROM {table} WHERE key=?", [(digest,) for digest in [key.digest, *idle]])
            db.execute("DELETE FROM failures WHERE at<?", (now - BUILD_BACKOFF,))
            db.execute(
                "INSERT INTO meta VALUES(?,?,?,?,?,?,?,?)",
                (key.digest, root, blob_digest(blobs), json.dumps(inputs, sort_keys=True), now, now, 0, reason),
            )
            db.execute("INSERT INTO blobs VALUES(?,?)", (key.digest, encode(dict(blobs))))
            self.write_fresh(db, key, results)
            db.executemany(
                "INSERT INTO lookups VALUES(?,?,?)",
                [(key.digest, name, encode(value)) for name, value in lookups.items()],
            )
        # The key's own root was given its row just before (`alias_root`), even when its old index was idle.
        self.drop_roots([digest for digest in idle if digest != key.digest], now - IDLE_SECONDS)

    def drop_roots(self, digests: list[str], cutoff: int) -> None:
        """Deletes the change-store roots of the indexes `digests` names, which the sidecar
        dropped, when their row was written before `cutoff`, the idle bound. The index's row is the
        only one under its identity, whatever the clone, and an idle index's row is no newer than
        its last patch. A newer row is another clone's first run of that key: it writes the key's
        fresh root (`alias_root`) before it builds the index, so the sidecar can still hold the
        key as idle meanwhile. If that build then fails, the key keeps its idle meta, and a later
        prune drops the meta and keeps the fresh root, which no index then names: it costs bytes
        only, until byte pressure evicts it or the key's next first run replaces it. A store that
        cannot take the write leaves the rows to byte pressure, which evicts the oldest root first:
        the first run that calls this has built its index, and a cleanup must not fail it."""
        if not digests or not self.changes.exists():
            return
        try:
            with connect(self.changes) as db:
                drop_roots_before(db, [f"{VERSION}|{digest}" for digest in digests], cutoff)
        except (sqlite3.Error, OSError, Miss):
            return

    @contextmanager
    def patching(self) -> Iterator[sqlite3.Connection]:
        """The write transaction of a patch (`patch`), taken at once or not at all within
        `AFTER_VERDICT_TIMEOUT` (sqlite3.OperationalError). The patch takes it before the change
        store moves: a patch that gives up then leaves both stores as they were, where one that
        gave up after the change store moved would leave a torn pair, which costs the next check
        a first run."""
        with self.connect(AFTER_VERDICT_TIMEOUT) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def holds(db: sqlite3.Connection, key: IndexKey, parent: bytes) -> bool:
        """Whether the index of `key` still names the root `parent` a patch was computed from."""
        row = db.execute("SELECT root FROM meta WHERE key=?", (key.digest,)).fetchone()
        return row is not None and row[0] == parent

    def torn(self, key: IndexKey, root: bytes) -> bool:
        """Whether the index of `key` keeps `root`, which its change-store root is not. A patch moves
        the change store before the index and holds the index's write lock through both, so with the
        lock taken, no patch of another check is half done."""
        with self.patching() as db:
            return self.holds(db, key, root)

    def patch(
        self,
        db: sqlite3.Connection,
        key: IndexKey,
        parent: bytes,
        root: bytes,
        blobs: Mapping[str, str],
        written: Mapping[str, FileResults],
        dropped: Iterable[str],
        lazy: LazyPatch | None = None,
        replaced: Mapping[str, str] | None = None,
        lookups: Mapping[str, Any] | None = None,
    ) -> bool:
        """The patch of section 7.2. False when another check patched the index since `parent`
        was read: this one then writes nothing. With no `lazy`, the lazy parts are dropped: they
        no longer pair with the new root. `replaced` names, per written path, the blob it had in
        the index that holds no stored results, as a file with nothing to keep has: it is kept as
        an older version with no results, so a retry of a blocked commit still finds HEAD's.
        `lookups` replace the stored lookups of their names. `db` is the transaction of
        `patching`."""
        row = db.execute("SELECT root,patches FROM meta WHERE key=?", (key.digest,)).fetchone()
        if row is None or row[0] != parent:
            return False
        patches = row[1] + 1
        db.execute(
            "UPDATE meta SET root=?,digest=?,patched=?,patches=? WHERE key=?",
            (root, blob_digest(blobs), int(time.time()), patches, key.digest),
        )
        db.execute("UPDATE blobs SET body=? WHERE key=?", (encode(dict(blobs)), key.digest))
        for path in sorted(set(dropped)):
            db.execute("DELETE FROM files WHERE key=? AND path=?", (key.digest, path))
            db.execute("DELETE FROM counts WHERE key=? AND path=?", (key.digest, path))
            db.execute("DELETE FROM pairs WHERE key=? AND path=?", (key.digest, path))
        for path, blob in sorted((replaced or {}).items()):
            db.execute(
                "INSERT OR IGNORE INTO files VALUES(?,?,?,?,?,?)",
                summed(key.digest, path, blob, row[1], FileResults(blob).body()),
            )
        self.write_results(db, key, written, patches)
        self.write_lazy(db, key, root, lazy)
        db.executemany(
            "INSERT OR REPLACE INTO lookups VALUES(?,?,?)",
            [(key.digest, name, encode(value)) for name, value in sorted((lookups or {}).items())],
        )
        return True

    @staticmethod
    def write_lazy(db: sqlite3.Connection, key: IndexKey, root: bytes, lazy: LazyPatch | None) -> None:
        """The lazy parts after a patch to `root`. A part `lazy` keeps (None) must be
        stored already: the patch of a check that opened it."""
        if lazy is None:
            for table in LAZY_TABLES:
                db.execute(f"DELETE FROM {table} WHERE key=?", (key.digest,))
            return
        digest = key.digest
        if lazy.full:
            db.execute("DELETE FROM handouts WHERE key=?", (digest,))
            db.execute("DELETE FROM offers WHERE key=?", (digest,))
        else:
            modules = [(digest, module) for module, _ in lazy.records]
            db.executemany("DELETE FROM handouts WHERE key=? AND module=?", modules)
            db.executemany("DELETE FROM offers WHERE key=? AND module=?", modules)
        handed = [(module, targets) for module, targets in lazy.records if targets is not None]
        db.executemany(
            "INSERT INTO handouts VALUES(?,?,?,?)",
            [
                summed(digest, module, json.dumps([list(pair) for pair in targets], separators=(",", ":")))
                for module, targets in handed
            ],
        )
        db.executemany(
            "INSERT OR IGNORE INTO offers VALUES(?,?,?,?)",
            [
                summed(digest, origin, module)
                for module, targets in handed
                for origin in sorted({origin for origin, _ in targets})
            ],
        )
        stored = db.execute("SELECT page,links FROM lazy WHERE key=?", (key.digest,)).fetchone()
        page = lazy.page if lazy.page is not None else stored[0] if stored else None
        links = lazy.links if lazy.links is not None else stored[1] if stored else None
        if page is None or links is None:
            # Nothing to keep the part from: the next check builds the lazy parts again.
            for table in LAZY_TABLES:
                db.execute(f"DELETE FROM {table} WHERE key=?", (key.digest,))
            return
        db.execute(
            "INSERT OR REPLACE INTO lazy VALUES(?,?,?,?,?,?)", (key.digest, root, lazy.kinds, page, lazy.owners, links)
        )

    @staticmethod
    def write_fresh(db: sqlite3.Connection, key: IndexKey, results: Mapping[str, FileResults]) -> None:
        """A first run's results, as `write_results` writes them into a key with no rows: the
        build deleted the key's rows in the same transaction, so nothing is trimmed or replaced,
        and each table takes its rows in the order `write_results` gives them."""
        digest = key.digest
        items = sorted(results.items())
        db.executemany(
            "INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?)",
            [summed(digest, path, found.blob, 0, found.body()) for path, found in items],
        )
        db.executemany(
            "INSERT INTO counts VALUES(?,?,?,?,?)",
            [summed(digest, line, path, n) for path, found in items for line, n in sorted(found.counts.items()) if n],
        )
        db.executemany(
            "INSERT INTO pairs VALUES(?,?,?,?,?,?,?,?)",
            [
                summed(digest, rule, path, src, dst, core, pack)
                for path, found in items
                for rule, src, dst, core, pack in found.pairs
            ],
        )

    @staticmethod
    def write_results(db: sqlite3.Connection, key: IndexKey, results: Mapping[str, FileResults], written: int) -> None:
        """Each path's results at its blob, its ledger counts and group pairs as the newest, and at
        most `KEPT_BLOBS` blobs kept per path."""
        for path, found in sorted(results.items()):
            db.execute(
                "INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?)",
                summed(key.digest, path, found.blob, written, found.body()),
            )
            db.execute(
                "DELETE FROM files WHERE key=? AND path=? AND blob NOT IN "
                "(SELECT blob FROM files WHERE key=? AND path=? ORDER BY written DESC LIMIT ?)",
                (key.digest, path, key.digest, path, KEPT_BLOBS),
            )
            db.execute("DELETE FROM counts WHERE key=? AND path=?", (key.digest, path))
            db.executemany(
                "INSERT INTO counts VALUES(?,?,?,?,?)",
                [summed(key.digest, line, path, n) for line, n in sorted(found.counts.items()) if n],
            )
            db.execute("DELETE FROM pairs WHERE key=? AND path=?", (key.digest, path))
            db.executemany(
                "INSERT INTO pairs VALUES(?,?,?,?,?,?,?,?)",
                [summed(key.digest, rule, path, src, dst, core, pack) for rule, src, dst, core, pack in found.pairs],
            )


# ── the rolled tree ─────────────────────────────────────────────────


def staged_sources(listing: TreeListing) -> dict[str, str]:
    """path -> blob of every source file of a tree, as `BlobSnapshot.tree` reads it. Only a link
    asks `Listing.blob` to follow it: a regular file's blob is its own, and the loop runs over
    every path of the tree on every check."""
    out: dict[str, str] = {}
    for path, mode in listing.modes.items():
        if mode == SUBMODULE_MODE or not path.endswith(SOURCE_SUFFIXES):
            continue
        found = listing.blob(path) if mode == LINK_MODE else listing.blobs.get(path)
        out[path] = found or NULL_OID
    return out


@dataclass(frozen=True)
class Changes:
    """What one focused check reads against the index (section 4, step 3).

    `commit`: the source paths the commit stages. `dirty`: those whose staged blob differs from the
    index's, adds and deletes included. `stale`: every other source path whose blob differs between
    the index and the staged tree. `modified_stale`: the stale paths both sides hold, the only ones
    a refresh can relink without a new listing. `added_stale`: the stale paths only the staged tree
    holds. `rolled`: the link's source blobs, the index's with the commit's applied and with the
    `linked` stale adds at their staged blobs."""

    commit: frozenset[str]
    dirty: frozenset[str]
    stale: frozenset[str]
    modified_stale: frozenset[str]
    added_stale: frozenset[str]
    rolled: dict[str, str]

    @staticmethod
    def of(
        index: Mapping[str, str], staged: Mapping[str, str], commit: Iterable[str], linked: Iterable[str] = ()
    ) -> Changes:
        committed = frozenset(path for path in commit if is_source(path))
        rolled = {path: oid for path, oid in index.items() if path not in committed}
        for path in committed:
            oid = staged.get(path)
            if oid is not None:
                rolled[path] = oid
        for path in linked:
            rolled[path] = staged[path]
        dirty = frozenset(path for path in committed if staged.get(path) != index.get(path))
        stale = frozenset(
            path
            for path in index.keys() | staged.keys()
            if path not in committed and staged.get(path) != index.get(path)
        )
        modified = frozenset(path for path in stale if path in index and path in staged)
        added = frozenset(path for path in stale if path not in index)
        return Changes(committed, dirty, stale, modified, added, rolled)

    def refreshed(self, paths: Iterable[str], staged: Mapping[str, str]) -> dict[str, str]:
        """The rolled blobs with `paths` (modified stale files) at their staged blobs."""
        out = dict(self.rolled)
        for path in paths:
            out[path] = staged[path]
        return out


def rolled_listing(staged: TreeListing, rolled: Mapping[str, str], staged_blobs: Mapping[str, str]) -> TreeListing:
    """The staged tree's listing with every source file at its rolled blob. A source path whose
    rolled blob is the staged one keeps git's entry, a link included; any other is a regular file
    that holds the rolled blob, and a source path the rolled tree lacks is left out. Paths stay
    in git's order: the copies of the staged maps keep it, and only rolled paths the staged tree
    lacks need a sort. `staged_blobs` is `staged_sources(staged)`: the walk touches only the
    source paths, as a listing holds no submodule and the rolled tree holds only sources."""
    modes = dict(staged.modes)
    blobs = dict(staged.blobs)
    links = dict(staged.link_oids)
    for path, blob in staged_blobs.items():
        oid = rolled.get(path)
        if oid == blob:
            continue
        if oid is None:
            del modes[path]
            blobs.pop(path, None)
            links.pop(path, None)
            continue
        modes[path] = REGULAR_MODE
        blobs[path] = oid
        links.pop(path, None)
    missing = [path for path in rolled if path not in staged.modes]
    for path in missing:
        modes[path] = REGULAR_MODE
        blobs[path] = rolled[path]
    if missing:
        modes = dict(sorted(modes.items(), key=lambda item: item[0].encode()))
    return TreeListing(staged.repo, modes, blobs, links)


def module_paths(native: Any, roots: list[str], paths: Iterable[str]) -> dict[str, str]:
    """module -> path for `paths`, by the link's module namer."""
    ordered = sorted(paths)
    if not ordered:
        return {}
    return {module: path for module, path in zip(native.module_names(roots, ordered), ordered, strict=True) if module}


def named_by(name: str, modules: Mapping[str, str]) -> str | None:
    """The path of the longest module of `modules` that `name` is or starts with."""
    found = longest_prefix(name, modules.__contains__)
    return modules[found] if found is not None else None


def named_paths(names: Iterable[str], modules: Mapping[str, str]) -> set[str]:
    """The paths of the modules of `modules` that `names` name, each by its longest module."""
    found = {named_by(name, modules) for name in names if name}
    return {path for path in found if path is not None}
