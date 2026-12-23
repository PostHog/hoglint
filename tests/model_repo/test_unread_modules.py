"""The line that leaves the names of every module unread (CASES.md `UM`): one handoff of any module
at module level makes unknowns in files nobody touched. The rows of those files cannot name it, so
the text prints it once under the verdict and the JSON carries it as `unread_modules`. No verdict
reads it."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hoglint.report import View
from native.require import native_module

from model_repo.harness import copy_tree, stub_site
from model_repo.test_hook_output import FAILING_CLAIMS, compare, git, hook, run, write

FIRST = "posthog/api/module_files.py"
SECOND = "products/depot/backend/logic/module_paths.py"
HANDOFF = 'import sys\n\nFILES = [getattr(m, "__file__", None) for m in list(sys.modules.values())]\n'
MOVED = "# moved down one line\n" + HANDOFF
NAMED = "hoglint cannot tell which modules this line changes"


def compare_json(repo: Path, work: Path) -> dict[str, Any]:
    out = run(repo, work, lambda c: c.compare("base", View("hoglint compare", json=True)))
    found: dict[str, Any] = json.loads(out.split("\n", 1)[1])
    return found


@pytest.fixture(scope="module")
def clean(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """The model repository with a clean check, committed as `base`."""
    native_module()
    root = tmp_path_factory.mktemp("unread-modules")
    repo = root / "repo"
    with pytest.MonkeyPatch.context() as patch, stub_site():
        patch.setenv("XDG_CACHE_HOME", str(root / "cache"))
        copy_tree(repo)
        for product in FAILING_CLAIMS:
            (repo / "products" / product / "turbo.json").unlink()
        write(repo, "hoglint.exceptions.toml", "schema = 1\n")
        assert run(repo, root / "ledger", lambda c: c.check(False, True, False, True)).startswith("exit 0")
        commit(repo, "base")
        git(repo, "branch", "base")
        yield repo


def accept(repo: Path, work: Path) -> None:
    """Commits the tree, whose line leaves every module unread, as code the repository lives with:
    no product claims a level, and the ledger holds the levels that are left."""
    for claim in repo.glob("products/*/turbo.json"):
        claim.unlink()
    run(repo, work, lambda c: c.check(False, True, False, True, drop_levels=True))
    commit(repo, "accept")


def commit(repo: Path, message: str) -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)


@pytest.fixture
def repo(clean: Path, tmp_path: Path) -> Path:
    shutil.copytree(clean, tmp_path / "repo", symlinks=True)
    git(tmp_path / "repo", "checkout", "-q", "-b", "head")
    return tmp_path / "repo"


def test_compare_names_the_line_once_above_the_rows_it_causes(repo: Path, tmp_path: Path) -> None:
    write(repo, FIRST, HANDOFF)
    commit(repo, "head")
    out = run(repo, tmp_path / "text", compare)
    assert out.startswith("exit 2"), out
    assert out.splitlines()[2].startswith(f"{FIRST}:3: {NAMED}"), out
    assert out.count(NAMED) == 1, out
    data = compare_json(repo, tmp_path / "json")
    assert data["exit_code"] == 2
    origin = data["check"]["unread_modules"]
    assert (origin["path"], origin["line"], origin["others"]) == (FIRST, 3, 0)
    assert any(row["path"] != FIRST for row in data["check"]["unknowns"] if row["cause"] == "introduced")


# A change that counts for any module only because another line leaves every module unread: a key
# that names one module, bound in a file the origin may rebind, and a package's path, which only a
# change of the import hooks makes any module's.
KEYED = 'import sys\n\nSTUB = "module_stub"\nsys.modules[STUB] = object()\n'
HOOKED = "import sys\n\nsys.meta_path.append(object())\n"
LISTED = (
    'import importlib\nimport pkgutil\n\nPACKAGE = importlib.import_module("depot" + "s")\n'
    "NAMES = [m.name for m in pkgutil.iter_modules(PACKAGE.__path__)]\n"
)


@pytest.mark.parametrize(
    ("files", "path"),
    [({FIRST: HANDOFF, SECOND: KEYED}, FIRST), ({FIRST: LISTED, SECOND: HOOKED}, SECOND)],
    ids=["keyed-store", "listed-package"],
)
def test_a_line_that_only_follows_another_is_not_named(
    repo: Path, tmp_path: Path, files: dict[str, str], path: str
) -> None:
    for name, text in files.items():
        write(repo, name, text)
    commit(repo, "head")
    origin = compare_json(repo, tmp_path / "json")["check"]["unread_modules"]
    assert (origin["path"], origin["line"], origin["others"]) == (path, 3, 0)


def test_two_lines_of_one_file_are_both_counted(repo: Path, tmp_path: Path) -> None:
    write(repo, FIRST, HANDOFF + "NAMES = [str(m) for m in list(sys.modules.values())]\n")
    commit(repo, "head")
    origin = compare_json(repo, tmp_path / "json")["check"]["unread_modules"]
    assert (origin["path"], origin["line"], origin["others"]) == (FIRST, 3, 1)


def test_two_lines_name_the_first_by_path(repo: Path, tmp_path: Path) -> None:
    write(repo, SECOND, HANDOFF)
    write(repo, FIRST, MOVED)
    commit(repo, "head")
    origin = compare_json(repo, tmp_path / "json")["check"]["unread_modules"]
    assert (origin["path"], origin["line"], origin["others"]) == (FIRST, 4, 1)
    assert "or from 1 other line like it" in origin["text"]


def test_an_old_line_that_moves_stays_inherited(repo: Path, tmp_path: Path) -> None:
    write(repo, FIRST, HANDOFF)
    accept(repo, tmp_path / "ledger")
    git(repo, "branch", "-f", "base")
    write(repo, FIRST, MOVED)
    commit(repo, "head")
    data = compare_json(repo, tmp_path / "json")
    assert data["exit_code"] == 0, data["headline"]
    assert data["counts"]["old_unknowns"] > 0
    assert "unread_modules" not in data["check"]


def test_the_staged_check_names_the_line(repo: Path, tmp_path: Path) -> None:
    write(repo, FIRST, HANDOFF)
    git(repo, "add", "-A")
    out = run(repo, tmp_path / "hook", hook)
    assert out.startswith("exit 2"), out
    assert out.splitlines()[2].startswith(f"{FIRST}:3: {NAMED}"), out
    assert out.count(NAMED) == 1, out
