"""The stamp of the `watched` document (D150): `head`, `dirty` and `inputs`, on a committed copy
of the model repository."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hoglint.stamp import read_head

from model_repo.harness import PRESET, PRESET_IN_TREE, TREE, copy_tree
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


def commit_all(repo: Path, message: str) -> None:
    git(repo, "add", "-A", "--", DEPOT)
    git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        message,
    )


@pytest.mark.parametrize("name", ['with"quote.py', "line\nbreak.py", '"leading.py'])
def test_an_odd_file_name_is_hashed(committed: Path, tmp_path: Path, name: str) -> None:
    clean = stamp(committed, tmp_path / "a")
    (committed / DEPOT / "backend" / name).write_text("X = 1\n")
    answer = stamp(committed, tmp_path / "b")
    assert answer["inputs"] is not None
    assert answer["inputs"] != clean["inputs"]


def test_inputs_hash_the_bytes_read_not_the_filtered_bytes(committed: Path, tmp_path: Path) -> None:
    """A clean-filter driver rewrites a file on `git add`; the scan reads the file as it is."""
    git(committed, "config", "filter.shout.clean", "tr a-z A-Z")
    (committed / ".gitattributes").write_text("*.shout.py filter=shout\n")
    clean = stamp(committed, tmp_path / "a")
    (committed / DEPOT / "backend" / "x.shout.py").write_text("value = 1\n")
    first = stamp(committed, tmp_path / "b")
    (committed / DEPOT / "backend" / "x.shout.py").write_text("value = 2\n")
    second = stamp(committed, tmp_path / "c")
    assert len({clean["inputs"], first["inputs"], second["inputs"]}) == 3


def test_a_staged_file_with_a_clean_filter_keeps_inputs_when_committed(committed: Path, tmp_path: Path) -> None:
    """The scan reads the index blob (the filtered bytes), so `inputs` describes those, not the
    working tree's, and committing the same snapshot leaves it as it was."""
    git(committed, "config", "filter.shout.clean", "tr a-z A-Z")
    (committed / ".gitattributes").write_text("*.shout.py filter=shout\n")
    (committed / DEPOT / "backend" / "x.shout.py").write_text("value = 1\n")
    git(committed, "add", ".gitattributes", f"{DEPOT}/backend/x.shout.py")
    staged = stamp(committed, tmp_path / "a")
    commit_all(committed, "filtered")
    git(committed, "add", ".gitattributes")
    after = stamp(committed, tmp_path / "b")
    assert staged["inputs"] is not None
    assert after["inputs"] == staged["inputs"]


def test_inputs_do_not_depend_on_the_object_format(tmp_path: Path) -> None:
    """In a SHA-256 repository a committed file and a modified one hash the same way."""
    repo = tmp_path / "repo"
    shutil.copytree(TREE, repo)
    (repo / PRESET_IN_TREE).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(PRESET, repo / PRESET_IN_TREE)
    init = subprocess.run(["git", "init", "-q", "--object-format=sha256", str(repo)], capture_output=True, check=False)
    if init.returncode != 0:
        pytest.skip("git lacks SHA-256 repositories")
    lay_derived(repo)
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", "commit", "-qm", "m")
    (repo / TRACKED).write_text((repo / TRACKED).read_text() + "\n# changed\n")
    before = stamp(repo, tmp_path / "a")
    commit_all(repo, "edit")
    after = stamp(repo, tmp_path / "b")
    assert len(before["head"]) == 64
    assert before["inputs"] is not None
    assert after["inputs"] == before["inputs"]


def test_a_link_to_a_changed_file_hashes_the_target(committed: Path, tmp_path: Path) -> None:
    """Committing the same content must not move inputs, for a link whose target was edited."""
    link = committed / DEPOT / "backend" / "alias.py"
    link.symlink_to("logic/restock_rules.py")
    commit_all(committed, "link")
    clean = stamp(committed, tmp_path / "a")
    (committed / TRACKED).write_text((committed / TRACKED).read_text() + "\n# changed\n")
    before = stamp(committed, tmp_path / "b")
    assert before["inputs"] != clean["inputs"]
    commit_all(committed, "edit")
    after = stamp(committed, tmp_path / "c")
    assert after["inputs"] == before["inputs"]


def test_an_unreadable_scanned_file_nulls_inputs_and_says_why(committed: Path, tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads every file")
    hidden = committed / DEPOT / "backend" / "hidden.py"
    hidden.write_text("X = 1\n")
    hidden.chmod(0)
    try:
        answer = stamp(committed, tmp_path)
    finally:
        hidden.chmod(0o644)
    assert answer["inputs"] is None
    assert answer["head"] == git(committed, "rev-parse", "HEAD")
    assert answer["dirty"] is False
    assert answer["complete"] is False
    assert f"inputs: cannot read {DEPOT}/backend/hidden.py" in answer["problems"]


def test_a_deleted_watched_zone_file_is_dirty(committed: Path, tmp_path: Path) -> None:
    # An untracked scanned file makes the run read the working tree, not HEAD's tree, so the
    # deleted file is gone from the listing and only HEAD's zone layout says it was watched.
    (committed / DEPOT / "backend" / "generated_by_ci.py").write_text("X = 1\n")
    (committed / DEPOT / "backend/migrations/max_migration.txt").unlink()  # watched: zone migrations
    assert stamp(committed, tmp_path)["dirty"] is True


def test_a_deleted_unwatched_file_is_not_dirty(committed: Path, tmp_path: Path) -> None:
    (committed / DEPOT / "backend" / "generated_by_ci.py").write_text("X = 1\n")
    (committed / DEPOT / "backend/logic/README.md").unlink()  # in no watched zone
    assert stamp(committed, tmp_path)["dirty"] is False
