from __future__ import annotations

import os
import fcntl
from pathlib import Path

import pytest

from hoglint.ledger.cache import (
    FACT_STORE,
    MEMO_STORE,
    OWN_PRUNE,
    STORES,
    SUMMARY_STORE,
    WARM_LOCKS,
    AnswerStore,
    Recording,
    RunStores,
    Store,
    StoreList,
)
from hoglint.ledger.store import CacheRoot
from hoglint.native.answer_store import store_lock
from hoglint.native.replay import COLD_SWITCHES, REUSE_SWITCHES

NEW = Store(
    "new-store",
    "new",
    shared=False,
    warning="the new store is not usable: {error}",
    pruner=OWN_PRUNE,
    switch="HOGLINT_TEST_NEW_STORE",
    off="1",
)
OLD = 1_000_000.0


def test_a_store_added_to_the_list_reaches_every_view_with_no_other_edit(tmp_path: Path) -> None:
    listed = StoreList((*STORES.stores, NEW), (*STORES.recordings, Recording("new-recording", "HOGLINT_TEST_RECORD")))
    assert listed.cold_environment() == {**STORES.cold_environment(), "HOGLINT_TEST_NEW_STORE": "1"}
    assert set(listed.switches()) == {*STORES.switches(), "HOGLINT_TEST_NEW_STORE", "HOGLINT_TEST_RECORD"}
    assert RunStores({}, listed).record()["new-store"] == "unused"
    assert RunStores({"HOGLINT_TEST_NEW_STORE": "1"}, listed).record()["new-store"] == "off"
    for directory in ("new", "summaries"):
        (tmp_path / directory).mkdir()
        (tmp_path / directory / "entry").write_text("old")
        os.utime(tmp_path / directory / "entry", (OLD, OLD))
    CacheRoot(tmp_path, listed=listed).prune()
    assert (tmp_path / "new" / "entry").exists()
    assert not (tmp_path / "summaries" / "entry").exists()


def test_the_prune_leaves_the_warm_locks_alone(tmp_path: Path) -> None:
    """A lock file a warm holds must keep its inode: one the prune unlinked would let the next warm
    lock a new file while the first still runs. The files are empty, so they cost no bytes."""
    lock = tmp_path / WARM_LOCKS / "base-engine.lock"
    lock.parent.mkdir()
    lock.touch()
    os.utime(lock, (OLD, OLD))
    os.utime(lock.parent, (OLD, OLD))
    inode = lock.stat().st_ino
    CacheRoot(tmp_path, max_bytes=0).prune()
    assert lock.stat().st_ino == inode


def test_the_replay_switches_are_the_views_of_the_store_list() -> None:
    assert {store.name for store in STORES.stores if store.shared} == {
        "facts",
        "packs",
        "inputs",
        "extractors",
        "changes",
    }
    assert STORES.cold_environment() == COLD_SWITCHES
    assert set(STORES.switches()) == set(REUSE_SWITCHES)


def test_the_first_failed_store_warns_in_one_line_with_its_own_text(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(RunStores, "warned", set())
    stores = RunStores({})
    stores.fail(MEMO_STORE.name, OSError("locked"))
    stores.fail(MEMO_STORE.name, OSError("locked again"))
    stores.fail(SUMMARY_STORE.name, OSError("disk full"), "writing a summary")
    RunStores({}).fail(FACT_STORE.name, OSError("damaged"))
    assert capsys.readouterr().err.splitlines() == [
        "hoglint: the pack memo is not usable, so this run runs every pack item and stores none: locked",
    ]
    assert stores.record()[MEMO_STORE.name] == "failed"
    assert stores.record()[SUMMARY_STORE.name] == "failed"
    assert stores.record()[FACT_STORE.name] == "unused"


@pytest.mark.parametrize(
    ("environ", "off", "memo_mode", "trace"),
    [
        ({}, set(), "", False),
        ({"HOGLINT_PACK_MEMO": "trace", "HOGLINT_LINK_TRACE": "1"}, {"pack-memo"}, "trace", True),
        (
            {"HOGLINT_PACK_MEMO": "off", "HOGLINT_NO_ANSWER_CACHE": "1"},
            {
                "pack-memo",
                "changes",
                "focused",
                "site-packages",
                "turbo",
                "parsed",
                "rule-answers",
                "inputs",
                "policy-hints",
            },
            "off",
            False,
        ),
    ],
)
def test_the_run_stores_read_each_switch_once_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, environ: dict[str, str], off: set[str], memo_mode: str, trace: bool
) -> None:
    stores = RunStores(environ)
    assert {name for name, state in stores.record().items() if state == "off"} == off
    assert (stores.memo_mode(), stores.trace_on()) == (memo_mode, trace)
    for name in STORES.switches():
        monkeypatch.delenv(name, raising=False)
    with stores.as_current():
        assert AnswerStore.off() is ("turbo" in off)
    assert not AnswerStore.off()


def test_prune_keeps_the_change_database_and_sidecars_together(tmp_path: Path) -> None:
    directory = tmp_path / "changes"
    directory.mkdir()
    files = [directory / ("v1.sqlite" + suffix) for suffix in ("", "-wal", "-shm")]
    for path in files:
        path.write_bytes(b"old")
        os.utime(path, (OLD, OLD))
    with store_lock(files[0], fcntl.LOCK_SH):
        CacheRoot(tmp_path, max_bytes=0).prune()
        assert all(path.read_bytes() == b"old" for path in files)
    CacheRoot(tmp_path, max_bytes=0).prune()
    assert not any(path.exists() for path in files)


def test_the_prune_leaves_the_quick_checks_index_to_itself(tmp_path: Path) -> None:
    """The index is one SQLite file with its WAL, and its first runs' locks must keep their
    inodes: the cache root's prune skips the store, and the index prunes itself."""
    files = [tmp_path / "focused" / name for name in ("v1.sqlite", "v1.sqlite-wal", "build-key.lock")]
    files[0].parent.mkdir()
    for path in files:
        path.write_bytes(b"old")
        os.utime(path, (OLD, OLD))
    CacheRoot(tmp_path, max_bytes=0).prune()
    assert all(path.read_bytes() == b"old" for path in files)


def test_change_store_follows_answer_caching() -> None:
    assert RunStores({}).on("changes")
    assert not RunStores(STORES.cold_environment()).on("changes")
