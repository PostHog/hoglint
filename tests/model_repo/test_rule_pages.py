"""Fresh processes must publish identical pages for the same staged input."""

from __future__ import annotations

import os
import sys
import shutil
import subprocess
from pathlib import Path

import pytest

from hoglint.ledger.cache import RunStores
from hoglint.native import rules
from hoglint.native.answer_store import connect
from hoglint.native.memo_store import engine_id
from hoglint.rules.rule_store import RuleImage, RuleImages
from hoglint.source import DirectoryPackStore
from native.require import native_module

from model_repo.harness import copy_tree, stub_site
from model_repo.test_changes import plant
from model_repo.test_json_output import run_cli


def cold_pages(repo: Path, cache: Path, threads: str, seam: bool = True) -> RuleImages:
    """The rule images a first run of the hook's check writes in a fresh process. Only the change
    core's test seam (`NativeAnalysis.PARTIAL`, `seam`) writes any."""
    script = f"""from model_repo.harness import stub_site
from hoglint.cli import main
from hoglint.core.work import observations
from hoglint.native.analysis import NativeAnalysis
NativeAnalysis.PARTIAL = {seam}
observations.set([])
with stub_site():
    raise SystemExit(main())
"""
    env = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join(sys.path),
        XDG_CACHE_HOME=str(cache),
        HOGLINT_THREADS=threads,
        PYTHONHASHSEED="0" if threads == "1" else "1",
        # A cold cache makes the hook's check a first run, the only check that records.
        HOGLINT_NO_ANSWER_CACHE="",
    )
    subprocess.run(
        [sys.executable, "-c", script, "--repo", str(repo), "check", "--index", "--lines"], env=env, check=True
    )
    store = DirectoryPackStore(cache / "hoglint/answers/rules", RunStores(env))
    return RuleImages(store, engine_id(), False)


def answer_pages(cache: Path) -> dict[bytes, bytes]:
    with connect(cache / "hoglint/changes/v1.sqlite") as db:
        return dict(db.execute("SELECT digest, body FROM pages"))


def test_same_rule_pages_across_processes(tmp_path: Path) -> None:
    native_module()
    repo = tmp_path / "repo"
    copy_tree(repo)
    plant(repo)
    first = cold_pages(repo, tmp_path / "first", "1")
    second = cold_pages(repo, tmp_path / "second", "4")
    assert first.directory.get(RuleImage(b"frozen writers", [-7], None).token)
    assert any("257" in pages for pages in first.directory.values())
    assert first.directory.keys() == second.directory.keys()
    for token, pages in first.directory.items():
        assert pages.keys() == second.directory[token].keys()
        for number, digest in pages.items():
            body = first.get(token, int(number))
            assert body is not None
            assert digest == second.directory[token][number], (token, number)
            assert body == second.get(token, int(number))
    assert first.store.read(first.name) == second.store.read(second.name)
    answers = answer_pages(tmp_path / "first")
    assert answers
    assert answers == answer_pages(tmp_path / "second")


def test_plain_check_skips_page_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    parsed = []
    original = rules.policy

    def track(text: str) -> tuple[bytes, bytes]:
        parsed.append(text)
        return original(text)

    monkeypatch.setattr(rules, "policy", track)
    with stub_site():
        copy_tree(repo)
        plant(repo)
        assert run_cli(repo, "check")[0] in (0, 1)
    assert not parsed


def test_first_pages_with_and_without_saved_facts(tmp_path: Path) -> None:
    native_module()
    repo = tmp_path / "repo"
    copy_tree(repo)
    (repo / "posthog/aliases.py").write_text("Counts = dict[str, list[tuple[int, int]]]\n")
    (repo / "posthog/reader.py").write_text(
        "from posthog.aliases import Counts\nfrom typing import cast\nvalue = cast(Counts, {})\n"
    )
    plant(repo)
    empty, cached = tmp_path / "empty", tmp_path / "cached"
    first = cold_pages(repo, empty, "4")
    shutil.copytree(empty / "hoglint/facts", cached / "hoglint/facts")
    second = cold_pages(repo, cached, "4")
    assert first.directory
    assert first.directory == second.directory
    assert answer_pages(empty) == answer_pages(cached)
    with connect(empty / "hoglint/changes/v1.sqlite") as db:
        values = dict(db.execute("SELECT digest, body FROM objects"))
    assert values
    with connect(cached / "hoglint/changes/v1.sqlite") as db:
        assert values == dict(db.execute("SELECT digest, body FROM objects"))


def test_a_first_run_writes_no_rule_images_outside_the_seam(tmp_path: Path) -> None:
    """A first run judges its rules as main's full check does: it records its link, but writes no
    rule images, whose restored rows would judge the next first run through a second
    implementation of the verdict."""
    native_module()
    repo = tmp_path / "repo"
    copy_tree(repo)
    plant(repo)
    images = cold_pages(repo, tmp_path / "cache", "4", seam=False)
    assert answer_pages(tmp_path / "cache")
    assert images.directory == {}
