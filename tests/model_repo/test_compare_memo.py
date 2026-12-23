"""Full comparisons can reuse pack outputs without maintaining staged subscriptions."""

import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hoglint.cli import RunMemo
from hoglint.core import subscriptions
from hoglint.core.memo import MEMO_FILL, ItemOutput, ItemRun, PackMemo, StepMemo, Tracer, part_of
from hoglint.core.subscriptions import Pages, Subscription, stamp
from native.require import native_module

from model_repo.harness import copy_tree, stub_site
from model_repo.recording import full_check_only
from model_repo.test_changes import check, plant
from model_repo.test_hook_lines import base, repo  # noqa: F401
from model_repo.test_hook_output import ONE_FINDING, git, write
from model_repo.test_json_output import run_cli


def test_compare_skips_subscription_writes(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    native_module()
    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "change")
    edit = Pages.edit
    writes = 0

    def counted(self: Pages, name: str) -> dict[str, Any]:
        nonlocal writes
        writes += 1
        return edit(self, name)

    monkeypatch.setattr(Pages, "edit", counted)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "compare"))
    code, out, err = run_cli(repo, "compare", "--base", "HEAD^1", "--json")
    assert code in (0, 1), (out, err)
    assert writes == 0
    monkeypatch.setenv("HOGLINT_NO_ANSWER_CACHE", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "ordinary"))
    code, out, err = run_cli(repo, "check", "--index", "--lines")
    assert code in (0, 1), (out, err)
    assert writes == 0
    monkeypatch.setenv("HOGLINT_NO_ANSWER_CACHE", "")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "hook"))
    # The full check with the stores on, as plain `check --index` and a hand-off with no change
    # store run it: no capture, so no subscriptions.
    with monkeypatch.context() as patch:
        full_check_only(patch)
        code, out, err = run_cli(repo, "check", "--index", "--lines")
    assert code in (0, 1), (out, err)
    assert writes == 0
    # Only a build that links with a capture keeps staged subscriptions: here a quick check's
    # first run, since the cache holds no index.
    code, out, err = run_cli(repo, "check", "--index", "--lines")
    assert code in (0, 1), (out, err)
    assert writes > 0


def test_a_first_run_leaves_item_frames_for_builds_with_no_capture(
    repo: Path,  # noqa: F811 - the fixture
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first run keeps its pack outputs in subscriptions, and stores item frames beside them: the
    full check of the same tree, which links with no capture, then runs no stored pack item again
    and prints no memo-fill notice. The index holds HEAD's tree, so no HEAD build of the line
    scope leaves frames of its own."""
    native_module()
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    code, out, err = run_cli(repo, "check", "--index", "--lines")
    assert code in (0, 1), (out, err)
    ran: list[str] = []
    run = ItemRun.run

    def counted(self: ItemRun, key: str) -> ItemOutput:
        if self.memo is not None and self.memo.store is not None:
            ran.append(key)
        return run(self, key)

    monkeypatch.setattr(ItemRun, "run", counted)
    with monkeypatch.context() as patch:
        full_check_only(patch)
        # The first run's stored summary would stand in for the build.
        patch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
        code, out, err = run_cli(repo, "check", "--index", "--lines")
    assert code in (0, 1), (out, err)
    assert MEMO_FILL not in err
    assert ran == []


def subscription() -> Subscription:
    store: Any = SimpleNamespace(manifest=lambda _: None)
    inputs: Any = SimpleNamespace(identity="now", paths="paths", before="then", unknown=True)
    return Subscription(StepMemo("test", "key", store, None, Tracer()), inputs, ".keys")


def test_unencodable_item_retries_without_losing_neighbors() -> None:
    sub = subscription()
    keys = ["first", "other"]
    sub.order = stamp(keys)
    sub.memo.fresh[part_of("first")] = {"first": [[], [], None]}
    sub.replace(set(keys), keys)
    sub.meta = sub.pages.read("meta")
    assert sub.changes(keys) == {"other"}


def test_inconsistent_reads_restart_before_take() -> None:
    sub = subscription()
    seen = []
    calls = []

    def compute(key: str) -> ItemOutput:
        calls.append(key)
        sub.memo.fresh.setdefault(part_of(key), {})[key] = [[["sample", "q", key]], [], len(calls)]
        return ItemOutput([], len(calls))

    run: Any = SimpleNamespace(run=compute, items=SimpleNamespace(take=lambda key, data: seen.append(data)))
    sub.run(run, ["one", "two"], False)
    assert seen == [3, 4]
    assert not sub.memo.pending


def test_rank_fill_is_linear() -> None:
    class Keys(list[str]):
        def index(self, *args: Any) -> int:
            pytest.fail("linear search for each item")

    sub = subscription()
    keys = Keys(["one", "two", "three"])
    sub.meta = {"order": sub.order}
    sub.claims(keys, set(keys), keys)
    assert sub.ranks == {"one": 0, "two": 1, "three": 2}


def test_full_memo_does_not_compute_subscription_digest() -> None:
    tracer = PackMemo(None, "policy").tracer
    files: Any = object()
    tracer.files = files
    tracer.publish(["test"], lambda: pytest.fail("unused digest"))
    assert not tracer.public


@pytest.mark.parametrize("threads", ["1", "4"])
def test_first_pack_pages_use_staged_workers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, threads: str) -> None:
    native_module()
    project = tmp_path / "project"
    workers: set[int] = set()
    original = subscriptions.encode_body

    def track(value: object) -> tuple[str, bytes]:
        workers.add(threading.get_ident())
        return original(value)

    with stub_site():
        copy_tree(project)
        plant(project)
        monkeypatch.setenv("HOGLINT_THREADS", threads)
        monkeypatch.setattr(subscriptions, "encode_body", track)
        check(project, monkeypatch, oracle=False)
    assert workers
    assert bool(workers - {threading.get_ident()}) == (threads == "4")
