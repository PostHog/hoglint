"""The stamp of the `watched` document (D150): `head`, `dirty` and `inputs`, on a committed copy
of the model repository."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from hoglint.stamp import read_head

from model_repo.harness import copy_tree
from model_repo.test_watched import DEPOT, lay_derived, watched

TRACKED = f"{DEPOT}/backend/logic/restock_rules.py"


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return done.stdout.strip()


@pytest.fixture
def committed(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    copy_tree(repo)
    lay_derived(repo)
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", "commit", "-qm", "m")
    return repo


def stamp(repo: Path, tmp_path: Path) -> dict[str, Any]:
    answer, _ = watched(repo, tmp_path / "run")
    return answer


def test_a_clean_tree_names_head_and_is_not_dirty(committed: Path, tmp_path: Path) -> None:
    answer = stamp(committed, tmp_path)
    assert answer["head"] == git(committed, "rev-parse", "HEAD")
    assert answer["dirty"] is False
    assert len(answer["inputs"]) == 64


def test_a_modified_tracked_file_is_dirty_and_moves_inputs(committed: Path, tmp_path: Path) -> None:
    clean = stamp(committed, tmp_path / "a")
    (committed / TRACKED).write_text((committed / TRACKED).read_text() + "\n# changed\n")
    answer = stamp(committed, tmp_path / "b")
    assert answer["dirty"] is True
    assert answer["head"] == clean["head"]
    assert answer["inputs"] != clean["inputs"]


def test_a_deleted_tracked_file_is_dirty(committed: Path, tmp_path: Path) -> None:
    (committed / TRACKED).unlink()
    assert stamp(committed, tmp_path)["dirty"] is True


def test_an_untracked_scanned_file_is_not_dirty_but_moves_inputs(committed: Path, tmp_path: Path) -> None:
    clean = stamp(committed, tmp_path / "a")
    (committed / DEPOT / "backend" / "generated_by_ci.py").write_text("X = 1\n")
    answer = stamp(committed, tmp_path / "b")
    assert answer["dirty"] is False
    assert answer["inputs"] != clean["inputs"]


def test_inputs_follow_content_not_history(committed: Path, tmp_path: Path) -> None:
    """Committing the change moves head and clears dirty, and leaves inputs as they were."""
    (committed / TRACKED).write_text((committed / TRACKED).read_text() + "\n# changed\n")
    before = stamp(committed, tmp_path / "a")
    git(committed, "add", TRACKED)
    git(
        committed,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "n",
    )
    after = stamp(committed, tmp_path / "b")
    assert after["dirty"] is False
    assert after["head"] != before["head"]
    assert after["inputs"] == before["inputs"]


def test_outside_git_there_is_no_head(tmp_path: Path) -> None:
    assert read_head(tmp_path) is None


def test_a_repo_with_no_commit_has_no_head(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    assert read_head(tmp_path) is None
