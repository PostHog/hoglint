"""The staged diff the hook's line scope reads (`StagedLines`), from real git: the lines a commit
adds or edits, the lines it removes, and the files it adds, deletes and renames, whatever the
paths hold and whatever the user's git config says."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from hoglint import lines
from hoglint.lines import StagedLines


def git(repo: Path, *args: str) -> str:
    command = ["git", "-C", str(repo), "-c", "commit.gpgsign=false", "-c", "user.name=t", "-c", "user.email=t@t"]
    return subprocess.run([*command, *args], check=True, capture_output=True, text=True).stdout


def staged(repo: Path) -> StagedLines:
    head = git(repo, "rev-parse", "--verify", "--quiet", "HEAD^{tree}").strip() if (repo / ".git").exists() else ""
    return StagedLines.read(repo, head, git(repo, "write-tree").strip())


def numbered(count: int, word: str = "line") -> str:
    return "".join(f"{word} {number}\n" for number in range(1, count + 1))


def committed(repo: Path, files: dict[str, str]) -> None:
    """A repo whose one commit holds `files`, under a git config that changes what a porcelain
    diff prints."""
    git(repo, "init", "-q")
    git(repo, "config", "diff.noprefix", "true")
    git(repo, "config", "diff.mnemonicPrefix", "true")
    for path, text in files.items():
        (repo / path).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")


def test_an_edit_gives_its_added_and_removed_lines(tmp_path: Path) -> None:
    repo = tmp_path
    committed(repo, {"edited.py": numbered(10)})
    # Line 2 edited, line 5 removed, two lines added after line 8, one of which looks like a header.
    lines = numbered(10).splitlines()
    lines[1] = "line two"
    del lines[4]
    lines[7:7] = ["diff --git a/x b/x", "@@ -1 +1 @@"]
    (repo / "edited.py").write_text("\n".join(lines) + "\n")
    git(repo, "add", "-A")

    found = staged(repo)

    assert found.added["edited.py"] == {2, 8, 9}
    assert found.removed["edited.py"] == {2, 5}
    assert found.on_line("edited.py", 9)
    assert not found.on_line("edited.py", 3)


def test_new_and_deleted_files(tmp_path: Path) -> None:
    repo = tmp_path
    committed(repo, {"gone.py": numbered(3)})
    (repo / "gone.py").unlink()
    (repo / "new.py").write_text("x = 1\n")
    (repo / "empty.py").write_text("")
    git(repo, "add", "-A")

    found = staged(repo)

    assert found.new_files == {"new.py", "empty.py"}
    assert found.deleted_files == {"gone.py"}
    assert found.on_line("empty.py", 0)


def test_a_rename_owns_only_the_lines_it_edits(tmp_path: Path) -> None:
    repo = tmp_path
    committed(repo, {"moved.py": numbered(20), "moved and edited.py": numbered(20, "row")})
    (repo / "moved.py").rename(repo / "café\tmoved.py")
    text = numbered(20, "row").replace("row 7\n", "row seven\n")
    (repo / "moved and edited.py").unlink()
    (repo / "dir with space").mkdir()
    (repo / "dir with space" / "moved and edited.py").write_text(text)
    git(repo, "add", "-A")

    found = staged(repo)

    assert found.renamed_from == {"moved.py", "moved and edited.py"}
    assert found.added["dir with space/moved and edited.py"] == {7}
    assert found.removed["moved and edited.py"] == {7}
    assert "café\tmoved.py" in found.paths
    assert not found.added.get("café\tmoved.py")
    assert not found.on_line("café\tmoved.py", 1)


def test_a_first_commit_adds_every_file(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q")
    (tmp_path / "a.py").write_text(numbered(2))
    git(tmp_path, "add", "-A")
    found = StagedLines.read(tmp_path, "", git(tmp_path, "write-tree").strip())
    assert found.new_files == {"a.py"}
    assert found.on_line("a.py", 2)


def test_a_type_change_and_a_no_diff_attribute_keep_the_lines(tmp_path: Path) -> None:
    repo = tmp_path
    git(repo, "init", "-q")
    (repo / ".gitattributes").write_text("*.py -diff\n")
    (repo / "linked.py").write_text(numbered(2))
    (repo / "code.py").write_text(numbered(3))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    (repo / "linked.py").unlink()
    (repo / "linked.py").symlink_to("code.py")
    (repo / "code.py").write_text(numbered(3).replace("line 2", "line two"))
    git(repo, "add", "-A")

    found = staged(repo)

    assert found.added["code.py"] == {2}
    assert "linked.py" in found.paths


def test_a_large_binary_gets_no_patch_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path
    size = 4 * 1024 * 1024
    committed(repo, {"code.py": numbered(3)})
    (repo / "big.bin").write_bytes(os.urandom(size))
    (repo / "code.py").write_text(numbered(3).replace("line 2", "line two"))
    git(repo, "add", "-A")
    read: list[int] = []

    def counted(repo: Path, *args: str) -> bytes:
        output = real(repo, *args)
        read.append(len(output))
        return output

    real = lines.git_bytes
    monkeypatch.setattr(lines, "git_bytes", counted)

    found = staged(repo)

    assert found.added["code.py"] == {2}
    assert found.new_files == {"big.bin"}
    assert sum(read) < size // 100, read
