"""The answer store either yields the published value or reports a miss."""

from __future__ import annotations

import os
import fcntl
import sqlite3
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hoglint.ledger.envelope import Envelope
from hoglint.native import answer_store, changes
from hoglint.native.answer_store import KEEP, Miss, Overlay, Reader, connect, publish, quarantine, store_lock
from hoglint.native.changes import LinkInputs, Observation, root_key
from native.require import native_module


@pytest.mark.parametrize("damage", ["delete", "truncate", "root", "page"])
def test_damage(tmp_path: Path, damage: str) -> None:
    key = "answer/example"
    parts = native_module().Sections({key: b"original"})
    with connect(tmp_path / "store") as db:
        with pytest.raises(Miss):
            Reader(db, "missing")
        publish(db, "base", parts, "main")
        assert Reader(db, "base").get("unknown") is None
        with db:
            if damage == "root":
                db.execute("UPDATE roots SET body=x'00'")
            elif damage == "page":
                db.execute("UPDATE pages SET body=x'00'")
            elif damage == "truncate":
                db.execute("UPDATE objects SET body=x'00'")
            else:
                db.execute("DELETE FROM objects")
        with pytest.raises(Miss):
            Reader(db, "base").get(key)
        publish(db, "base", parts, "main", rebuild=True)
        assert Reader(db, "base").get(key) == b"original"


def test_publication(tmp_path: Path) -> None:

    path = tmp_path / "store"
    native = native_module()

    def update(i: int) -> None:
        with connect(path) as writer:
            publish(writer, str(i), native.Sections({"a": str(i).encode(), "b": b"shared"}), "primary")

    update(-1)
    with connect(path) as db:
        shared = native.Sections({"b": b"shared"})
        assert publish(db, "keep", shared, "other") == 0
        db.execute("BEGIN")
        before = Reader(db, "-1")
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(update, range(KEEP + 1)))
        assert before.get("a") == b"-1"
        db.rollback()
        with pytest.raises(Miss):
            Reader(db, "-1")
        roots = db.execute("SELECT identity FROM roots WHERE checkout='primary'").fetchall()
        assert len(roots) == KEEP
        assert Reader(db, "keep").get("b") == b"shared"
        for (identity,) in roots:
            root = Reader(db, identity)
            assert root.get("b") == b"shared"
            assert root.get("a") == identity.encode()


def test_expiry_budget_and_partial_revival(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native = native_module()
    monkeypatch.setattr("hoglint.native.answer_store.KEEP", 1)
    monkeypatch.setattr("hoglint.native.answer_store.RECLAIM_REFS", 1)
    # Force a collision so a single reference cannot empty this page.
    keys = []
    for i in range(100000):
        key = str(i)
        if sha256(key.encode()).hexdigest().startswith("abc"):
            keys.append(key)
            if len(keys) == 3:
                break
    assert len(keys) == 3
    old = native.Sections({k: k.encode() for k in keys})
    empty = native.Sections({})
    with connect(tmp_path / "store") as db:
        publish(db, "initial", old, "a")
        stats: dict[str, int] = {}
        publish(db, "retire", empty, "a", stats=stats)
        assert stats["pages_queued"] == stats["pages_retired"] == 1
        publish(db, "part", empty, "a", stats=stats)
        assert stats["refs_released"] == 1
        assert stats["pages_reclaimed"] == 0
        assert db.execute("SELECT released FROM retired").fetchall() == [(1,)]
        assert db.execute("SELECT count(*) FROM objects").fetchone() == (2,)
        assert publish(db, "revived", old, "a", stats=stats) == 2
        assert stats["pages_revived"] == 1
        assert stats["pages_queued"] == 0
        assert db.execute("SELECT count(*) FROM retired").fetchone() == (0,)
        assert db.execute("SELECT sum(n) FROM refs").fetchone() == (3,)
        for key in keys:
            assert Reader(db, "revived").get(key) == key.encode()
        for i in range(4):
            publish(db, str(i), empty, "a")
        for table in ("retired", "pages", "refs", "objects"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)


def test_capacity_rolls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native = native_module()
    cap = 1_000_000
    monkeypatch.setattr("hoglint.native.answer_store.MAX_DATABASE", cap)
    path = tmp_path / "store"
    with connect(path) as db:
        publish(db, "good", native.Sections({"k": b"old"}), "a")
        with pytest.raises(Miss, match="exceeds store capacity"):
            publish(db, "big", native.Sections({"k": os.urandom(cap * 2)}), "a")
        assert Reader(db, "good").get("k") == b"old"
        with pytest.raises(Miss):
            Reader(db, "big")
        publish(db, "new", native.Sections({"k": b"new"}), "a")
        assert Reader(db, "new").get("k") == b"new"
    assert path.stat().st_size <= cap


def test_store_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "v1.sqlite"
    for unit in ["v0.sqlite"]:
        for suffix in ["", "-wal", "-shm"]:
            (tmp_path / (unit + suffix)).write_bytes(b"old" * 50000)
    cap = 1_000_000
    monkeypatch.setattr("hoglint.native.answer_store.MAX_DATABASE", cap)
    newer = tmp_path / "v2.sqlite"
    newer.write_bytes(bytes(200000))
    parts = native_module().Sections({"key": b"shared"})
    deleted = tmp_path / "checkout"
    deleted.mkdir()
    with connect(path) as db:
        publish(db, "old", parts, str(deleted))
        deleted.rmdir()
        publish(db, "new", parts, str(tmp_path))
        with pytest.raises(Miss):
            Reader(db, "old")
        assert Reader(db, "new").get("key") == b"shared"
        assert (
            db.execute("PRAGMA max_page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0]
            <= cap - newer.stat().st_size
        )
    assert newer.exists()
    assert sum(entry.stat().st_size for entry in tmp_path.iterdir()) <= cap
    assert {e for e in tmp_path.iterdir() if e.stat().st_size} == {path, newer}


def test_quarantine_busy(tmp_path: Path) -> None:
    path = tmp_path / "store"
    with connect(path), pytest.raises(Miss, match="busy"):
        quarantine(path)
    with store_lock(path, fcntl.LOCK_EX), pytest.raises(Miss, match="busy"), connect(path):
        pytest.fail("reader acquired the lock")


def test_orphan_page(tmp_path: Path) -> None:
    path = tmp_path / "store"
    snap = LinkInputs(tmp_path, "head", {}, set(), [], "", None, "")
    native = native_module()
    parts = native.Sections({"example": b"data"})
    observer = Observation(snap, Envelope(), native, path)
    with connect(path) as db:
        publish(db, "old", parts, "old")
        with db:
            db.execute("DELETE FROM roots")
        with pytest.raises(sqlite3.IntegrityError):
            publish(db, "new", parts, "new")
        observer.save(db, parts, False)
        assert Reader(db, root_key(snap, Envelope(), snap.tree)).get("example") == b"data"


def test_reserve_before_admission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native = native_module()
    monkeypatch.setattr("hoglint.native.answer_store.MAX_DATABASE", 1_600_000)
    with connect(tmp_path / "store") as db:
        for i in range(4):
            publish(db, str(i), native.Sections({"k": os.urandom(220000)}), f"checkout{i}")
        assert db.execute("SELECT COUNT(*) FROM retired").fetchone() == (0,)
        body = os.urandom(540000)
        parts = native.Sections({"k": body})
        # The oldest root may still be the selected parent after a switch.
        stats: dict[str, int] = {}
        publish(db, "next", parts, "primary", protected="0", stats=stats)
        assert stats["pressure_evictions"] > 0
        assert stats["pages_reclaimed"] > 0
        assert stats["refs_released"] > 0
        assert Reader(db, "0").get("k") is not None
        assert Reader(db, "next").get("k") == body


def test_budget_shrinks_and_old_checkout_expires(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native = native_module()
    monkeypatch.setattr("hoglint.native.answer_store.MAX_DATABASE", 2_000_000)
    path = tmp_path / "v1.sqlite"
    with connect(path) as db:
        publish(db, "old", native.Sections({"k": os.urandom(1000000)}), "a")
    newer = tmp_path / "v2.sqlite"
    newer.write_bytes(bytes(1_100_000))
    with connect(path) as db:
        with pytest.raises(Miss):
            Reader(db, "old")
        small = native.Sections({"key": b"still fits"})
        publish(db, "idle", small, "a")
        with db:
            db.execute("UPDATE roots SET created=0")
        publish(db, "new", small, "b")
        with pytest.raises(Miss):
            Reader(db, "idle")
        assert Reader(db, "new").get("key") == b"still fits"
    assert newer.stat().st_size == 1_100_000
    assert path.stat().st_size <= 900_000


def test_overlay_rejects_replaced_parent(tmp_path: Path) -> None:
    native = native_module()
    with connect(tmp_path / "store") as db:
        initial = native.Sections({"answer/a": b"old", "read/a": b"one", "used": b"x"})
        publish(db, "parent", initial, "main")
        edit = native.Sections({"answer/a": b"new"})
        patch = Overlay(Reader(db, "parent"), edit, ["read/a"])
        expected = native.Sections({"answer/a": b"new", "used": b"x"})
        assert patch.directory == expected.directory
        publish(db, "parent", native.Sections({"answer/a": b"unrelated"}), "main")
        with pytest.raises(Miss, match="parent replaced"):
            publish(db, "child", patch, "main", protected="parent")
        with pytest.raises(Miss):
            Reader(db, "child")


def test_delta_publication_does_not_probe_unchanged_neighbors(tmp_path: Path) -> None:
    native = native_module()
    keys = [str(i) for i in range(50000) if sha256(str(i).encode()).hexdigest().startswith("abc")]
    assert len(keys) >= 3
    with connect(tmp_path / "store") as db:
        publish(db, "base", native.Sections({k: k.encode() for k in keys}), "a")
        delta = Overlay(Reader(db, "base"), native.Sections({keys[0]: b"changed"}), [])
        queries: list[str] = []
        db.set_trace_callback(queries.append)
        publish(db, "next", delta, "a", protected="base")
        db.set_trace_callback(None)
        for key in keys[1:]:
            assert Reader(db, "next").get(key) == key.encode()
            digest = sha256(key.encode()).digest()
            assert db.execute("SELECT n FROM refs WHERE digest=?", (digest,)).fetchone() == (2,)
            assert not any("FROM refs WHERE digest" in q and digest.hex() in q.lower() for q in queries)
        assert Reader(db, "base").get(keys[0]) == keys[0].encode()
        assert Reader(db, "next").get(keys[0]) == b"changed"


def test_stream_initial_root(tmp_path: Path) -> None:
    native = native_module()
    keys = {str(i): f"value {i}".encode() for i in range(512)}
    keys["dup"] = keys["0"]
    keys["big"] = b"compress me" * 2048
    with connect(tmp_path / "store") as db:
        queries: list[str] = []
        db.set_trace_callback(queries.append)
        written = publish(db, "base", native.Sections(keys), "checkout")
        # No reader can use a root before the first transaction commits.
        assert db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        db.set_trace_callback(None)
        assert written == len(set(keys.values()))
        assert not any("SELECT n FROM refs WHERE digest" in q for q in queries)
        reader = Reader(db, "base")
        assert all(reader.get(k) == v for k, v in keys.items())
        assert db.execute("SELECT n FROM refs WHERE digest=?", (sha256(keys["0"]).digest(),)).fetchone() == (2,)
    with connect(tmp_path / "store") as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert Reader(db, "base").get("big") == keys["big"]


@pytest.mark.parametrize("estimate", [0, 10**12])
def test_first_root_capacity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, estimate: int) -> None:
    attempts = []

    def full(*args: Any) -> None:
        attempts.append(1)
        error = sqlite3.OperationalError("full")
        error.sqlite_errorcode = sqlite3.SQLITE_FULL
        raise error

    monkeypatch.setattr(answer_store, "incoming", lambda *_: estimate)
    monkeypatch.setattr(answer_store, "admit", full)
    parts: Any = None
    with connect(tmp_path / "store") as db, pytest.raises(Miss):
        publish(db, "new", parts, "a")
    assert len(attempts) == (0 if estimate else 1)


def test_candidate_reader_holds_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "changes/v1.sqlite"
    monkeypatch.setattr(changes, "change_store", lambda: path)
    path.parent.mkdir()
    reader: Any = SimpleNamespace(directory=b"")
    link = SimpleNamespace(
        open_candidates=lambda *_: None,
        close_candidates=lambda: None,
        consumer_reads=lambda: (0, 0, 0, 0, 0),
    )
    active = changes.Capture("tree")
    active.candidate_link = link
    changes.open_candidates(active, reader, link, {})
    with pytest.raises(Miss, match="busy"), store_lock(path, fcntl.LOCK_EX):
        pass
    active.close_candidates()
    with store_lock(path, fcntl.LOCK_EX):
        assert active.candidate_link is None


def test_quarantine_on_delta_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "v1.sqlite"
    path.write_bytes(b"invalid sqlite header")
    snap = LinkInputs(tmp_path, "head", {}, set(), [], "", None, "")
    observer = Observation(snap, Envelope(), None, path)

    def damaged(*args: Any) -> None:
        with connect(path):
            pytest.fail("opened a corrupt database")

    monkeypatch.setattr(Observation, "incremental", damaged)
    observer.observe(SimpleNamespace(candidate_counts=lambda: (0, 0, 0, 0)), {"executed": []}, False)
    assert not path.exists()


def test_first_root_bulk_writes(tmp_path: Path) -> None:
    values = {str(i): bytes([i]) for i in range(64)}
    values.update(a=b"shared", b=b"shared", c=b"shared")
    with connect(tmp_path / "store") as db:
        statements: list[str] = []
        db.set_trace_callback(statements.append)
        publish(db, "base", native_module().Sections(values), "main")
        db.set_trace_callback(None)
        refs = dict(db.execute("SELECT digest,n FROM refs"))
        assert refs == Counter(sha256(body).digest() for body in values.values())
        revivals = [sql for sql in statements if sql.startswith("DELETE FROM retired WHERE digest=")]
        assert len(revivals) == 0
        writes = [sql for sql in statements if sql.startswith(("INSERT INTO refs", "UPDATE refs"))]
        assert 0 < len(writes) <= 2  # One bulk insert and one shared digest.
        inserts = [sql for sql in statements if sql.startswith("INSERT INTO objects")]
        assert 0 < len(inserts) <= 3  # Two full batches and one remaining object.
        reader = Reader(db, "base")
        assert {k: reader.get(k) for k in values} == values
