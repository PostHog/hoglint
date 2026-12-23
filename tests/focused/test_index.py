"""The quick check's index as a store: one first run per clone at a time, its own prune, and two
checks that open its stores at once."""

from __future__ import annotations

import sqlite3
import multiprocessing
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from hoglint.focused.index import BuildLock, FileResults, FocusedIndex, IndexDeleted, IndexKey, LazyPatch
from hoglint.native.answer_store import Miss, Overlay, Reader, alias_root, connect, publish
from hoglint.native.memo_store import MemoStore
from native.require import native_module

OLD = IndexKey("old-repo", "engine", "framework", "analysis", "python", "policy")
NEW = IndexKey("new-repo", "engine", "framework", "analysis", "python", "policy")
# A worktree of the same clone on another policy.
NEW_POLICY = IndexKey("new-repo", "engine", "framework", "analysis", "python", "another policy")
BLOBS = {"a.py": "1" * 40}
# Each round opens a store that is new to both processes. One round all but always met the race
# before the stores retried their setup, so a few rounds leave little room for a lucky pass.
ROUNDS = 5


def test_one_first_run_per_clone_at_a_time(tmp_path: Path) -> None:
    first, second = BuildLock(tmp_path, NEW), BuildLock(tmp_path, NEW_POLICY)
    assert first.take()
    assert not BuildLock(tmp_path, NEW).take()
    # Two first runs of one clone at once would hold two first runs' memory, whatever their keys.
    assert not second.take()
    other = BuildLock(tmp_path, OLD)
    assert other.take()
    first.release()
    assert second.take()
    second.release()
    other.release()


def test_a_first_run_drops_the_indexes_no_check_patched_for_a_month(tmp_path: Path) -> None:
    index = FocusedIndex(tmp_path / "focused" / "v2.sqlite")
    sections = native_module().Sections
    with connect(tmp_path / "changes" / "v1.sqlite") as db:
        for key in (OLD, NEW):
            publish(db, key.identity, sections({"answer": key.digest.encode()}), key.repository)
    index.build(OLD, b"root", BLOBS, {}, {}, {"symbol_facts": {}}, "no index")
    index.record_failure(OLD, "a failure past its backoff")
    with index.connect() as db, db:
        db.execute("UPDATE meta SET patched=0 WHERE key=?", (OLD.digest,))
        db.execute("UPDATE failures SET at=0 WHERE key=?", (OLD.digest,))
    # An idle index's root was written by its last patch, as long ago.
    with connect(tmp_path / "changes" / "v1.sqlite") as db, db:
        db.execute("UPDATE roots SET created=0 WHERE identity=?", (OLD.identity,))
    index.build(NEW, b"root", BLOBS, {}, {}, {"symbol_facts": {}}, "no index")
    assert (index.meta(OLD), index.blobs(OLD), index.lookup(OLD, "symbol_facts")) == (None, {}, None)
    with index.connect() as db:
        assert db.execute("SELECT count(*) FROM failures").fetchone() == (0,)
    assert index.meta(NEW) is not None
    assert index.blobs(NEW) == BLOBS
    # The dropped index's root goes with it, and its page waits for reclaim.
    with connect(tmp_path / "changes" / "v1.sqlite") as db:
        assert db.execute("SELECT identity FROM roots").fetchall() == [(NEW.identity,)]
        assert db.execute("SELECT count(*) FROM retired").fetchone() == (1,)


def test_a_prune_keeps_an_index_root_written_after_its_cutoff(tmp_path: Path) -> None:
    """Another clone's first run writes its key's fresh root (`alias_root`) before it builds the
    index, while the sidecar still holds that key's idle index. A first run of this clone that
    prunes in between drops the idle index, but not the fresh root: without it, the other clone's
    next check finds the index and no root, and pays one more first run."""
    index = FocusedIndex(tmp_path / "focused" / "v2.sqlite")
    sections = native_module().Sections
    store = tmp_path / "changes" / "v1.sqlite"
    index.build(OLD, b"root", BLOBS, {}, {}, {"symbol_facts": {}}, "no index")
    with index.connect() as db, db:
        db.execute("UPDATE meta SET patched=0 WHERE key=?", (OLD.digest,))
    with connect(store) as db:
        publish(db, "first run", sections({"answer": b"fresh"}), "worktree")
        alias_root(db, "first run", OLD.repository, OLD.identity)
    index.build(NEW, b"root", BLOBS, {}, {}, {"symbol_facts": {}}, "no index")
    assert index.meta(OLD) is None
    with connect(store) as db:
        assert db.execute("SELECT count(*) FROM roots WHERE identity=?", (OLD.identity,)).fetchone() == (1,)
        assert Reader(db, OLD.identity).get("answer") == b"fresh"


def test_a_first_run_that_replaces_an_index_root_leaves_no_page_behind(tmp_path: Path) -> None:
    """A first run of a key that already has an index replaces the index's row, which a patch
    moved onto pages of its own. Those pages are queued for reclaim, so a later root of another
    key that holds one of them is admitted: a page left behind fails its insert, and the save
    falls back to a rebuild that drops every other index's root."""
    sections = native_module().Sections
    with connect(tmp_path / "changes.sqlite") as db:
        publish(db, "first run", sections({"answer": b"first"}), "worktree")
        alias_root(db, "first run", "clone", NEW.identity)
        patched = Overlay(Reader(db, NEW.identity), sections({"answer": b"patched"}), [])
        publish(db, NEW.identity, patched, "clone", protected=NEW.identity)
        publish(db, "second first run", sections({"answer": b"second"}), "worktree")
        alias_root(db, "second first run", "clone", NEW.identity)
        publish(db, OLD.identity, sections({"answer": b"patched"}), "clone")
        answers = {identity: Reader(db, identity).get("answer") for identity in (NEW.identity, OLD.identity)}
    assert answers == {NEW.identity: b"second", OLD.identity: b"patched"}


LINE = '["core-internals",["app.a","app.b"]]'


@pytest.mark.parametrize(
    ("damage", "read"),
    [
        ("UPDATE counts SET n=0", lambda index: index.counts(NEW, [LINE])),
        ("UPDATE counts SET path='b.py'", lambda index: index.counts(NEW, [LINE])),
        ("UPDATE counts SET n=0", lambda index: index.rule_counts(NEW, "core-internals")),
        ("UPDATE pairs SET core=0", lambda index: index.pairs(NEW)),
        ("UPDATE files SET blob='" + "2" * 40 + "'", lambda index: index.results(NEW, ["a.py"])),
        ("UPDATE files SET written=9", lambda index: index.results(NEW, ["a.py"])),
        ("UPDATE handouts SET body='[]'", lambda index: index.hand_outs(NEW).handed("app.a")),
        ("UPDATE offers SET module='app.c'", lambda index: index.hand_outs(NEW).offering(["app.b"])),
    ],
    ids=["count", "count-path", "rule-count", "pair", "blob", "version", "hand-out", "offer"],
)
def test_a_changed_cell_of_a_stored_row_deletes_the_index(
    tmp_path: Path, damage: str, read: Callable[[FocusedIndex], object]
) -> None:
    """A cell that changes in place reads well, and a count, a blob or an offer decides a verdict."""
    index = FocusedIndex(tmp_path / "focused" / "v2.sqlite")
    found = FileResults(BLOBS["a.py"], counts={LINE: 1}, pairs=[["cycles", "app", "lib", 1, 0]])
    index.build(NEW, b"root", BLOBS, {}, {"a.py": found}, {}, "no index")
    lazy = LazyPatch("kinds", b"page", b"owners", b"links", [("app.a", [("app.b", "app.b.name")])], True)
    with index.patching() as db:
        assert index.patch(db, NEW, b"root", b"next root", BLOBS, {}, [], lazy)
    assert read(index)
    with index.connect() as db, db:
        assert db.execute(damage).rowcount == 1
    with pytest.raises(IndexDeleted):
        read(index)
    assert index.meta(NEW) is None


def open_after(start: Any, store: str, path: Path) -> str:
    """Opens `store` at `path` once the other process is ready too, and says how that went."""
    start.wait()
    try:
        if store == "sidecar":
            with FocusedIndex(path).connect() as db:
                db.execute("SELECT count(*) FROM meta").fetchone()
        elif store == "pack memo":
            # The store never raises: a setup SQLite turns down leaves it failed, so the check
            # runs every pack item and stores none.
            memo = MemoStore(path.parent, "engine")
            if memo.connect() is None:
                return f"the pack memo is {memo.state()}"
            memo.close()
        else:
            with connect(path) as db:
                db.execute("SELECT count(*) FROM roots").fetchone()
    except (sqlite3.Error, Miss) as error:
        return f"{type(error).__name__}: {error}"
    return "ok"


@pytest.mark.parametrize("store", ["sidecar", "change store", "pack memo"])
def test_two_checks_that_set_up_a_store_at_once_both_open_it(tmp_path: Path, store: str) -> None:
    """Two checks that start together on a machine with no sidecar or pack memo yet both create it,
    and two that start together right after the change store's first root both switch it to WAL.
    SQLite turns one of two such setups down at once, without its busy timeout: the setup waits for
    the other instead, so neither check takes the full check, or runs without the memo, for a store
    it could open."""
    context = multiprocessing.get_context("spawn")
    start = context.Manager().Barrier(2)
    opened: list[list[str]] = []
    with context.Pool(2) as pool:
        for n in range(ROUNDS):
            path = tmp_path / str(n) / "v1.sqlite"
            if store == "change store":
                # The first root is written before the store turns WAL on (`connect`).
                with connect(path) as db:
                    publish(db, "first run", native_module().Sections({"answer": b"first"}), "clone")
            opened.append(pool.starmap(open_after, [(start, store, path)] * 2))
    assert opened == [["ok", "ok"]] * ROUNDS
