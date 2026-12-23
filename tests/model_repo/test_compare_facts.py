"""Fresh comparisons save only the fact records that later builds can read."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from hoglint.ledger.envelope import FACTS, NATIVE, EngineSources
from native.require import native_module

from model_repo.test_hook_lines import base, repo  # noqa: F401
from model_repo.test_hook_output import ONE_FINDING, git, write
from model_repo.test_json_output import run_cli


def test_compare_stores_no_redundant_projection(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    native_module()
    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "change")
    cache = tmp_path / "compare"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    code, out, err = run_cli(repo, "compare", "--base", "HEAD^1", "--json")
    assert code in (0, 1), (out, err)
    (database,) = (cache / "hoglint/facts").glob("*.sqlite")
    with closing(sqlite3.connect(database)) as db:
        facts = db.execute("SELECT count(*) FROM facts").fetchone()[0]
        assert facts > 0
        assert db.execute("SELECT count(*) FROM records").fetchone()[0] == facts
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='projections'").fetchone():
            assert db.execute("SELECT count(*) FROM projections").fetchone()[0] == 0


def test_selection_sources_do_not_invalidate_facts() -> None:
    sources = EngineSources.read(Path(__file__).resolve().parents[2])
    assert sources is not None
    selected = {"src/link/demand.rs", "src/link/used.rs", "src/link/answer/limits.rs"}
    assert selected <= set(sources.files(NATIVE))
    assert selected.isdisjoint(sources.files(FACTS))
