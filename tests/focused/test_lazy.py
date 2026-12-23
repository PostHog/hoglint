"""Cut A2 of the focused check (docs/research/focused-design.md "Cut A2"): a check that installs only the views
its judgment reads and opens the index's symbol page prints what a check that installs every view
and builds the symbol facts over the whole link prints, byte for byte. Each test runs both on one
index: the whole path first, with the patch off, then the lazy one."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from hoglint.focused.check import FocusedCheck
from hoglint.focused.index import FocusedIndex
from model_repo.test_hook_lines import CLEAN_BADGE, PRICE_BADGE, base, repo  # noqa: F401 - fixtures
from model_repo.test_hook_output import ONE_FINDING, git, write
from model_repo.test_json_output import run_cli

PRICING = "products/catalog/backend/logic/pricing.py"
# A module the commit's file does not read.
SHARING = "posthog/api/sharing.py"
BASE_FILE = "posthog/api/lazy_base.py"
CHILD_FILE = "posthog/api/lazy_child.py"
BASE = "class LazyBase:\n    pass\n"
CHILD = "from posthog.api.lazy_base import LazyBase\n\n\nclass LazyChild(LazyBase):\n    pass\n"


SEEN: dict[str, Any] = {}
# What a check with the lazy path or the patch turned off replaces.
LAZY_VIEWS = FocusedCheck.lazy_views
PATCH = FocusedCheck.patch


@pytest.fixture(autouse=True)
def watch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keeps in `SEEN` what the last check did that its JSON does not say: how its link installed
    the views, whether its patch wrote the symbol page, and whether the index took the patch."""
    lazy_patch = FocusedCheck.lazy_patch
    patch = FocusedIndex.patch

    def seen_lazy_patch(self: FocusedCheck, capture: Any, *args: Any) -> Any:
        found = lazy_patch(self, capture, *args)
        lazy = capture.lazy
        SEEN.update(
            lazy=lazy.mode if lazy is not None else "off",
            view_files=lazy.files if lazy is not None else 0,
            symbol_page_written=found is not None and found.page is not None,
        )
        return found

    def seen_patch(self: FocusedIndex, *args: Any, **kwargs: Any) -> bool:
        SEEN["patched"] = patch(self, *args, **kwargs)
        return SEEN["patched"]

    monkeypatch.setattr(FocusedCheck, "lazy_patch", seen_lazy_patch)
    monkeypatch.setattr(FocusedIndex, "patch", seen_patch)


def check(root: Path, monkeypatch: pytest.MonkeyPatch, *, lazy: bool, patch: bool) -> tuple[int, str, str]:
    """`hoglint check --index --lines --json-out` as the hook runs it, on the lazy path or the
    whole one, patching the index or not: the exit code, what it printed, the JSON's text."""
    monkeypatch.setattr(FocusedCheck, "lazy_views", LAZY_VIEWS if lazy else lambda *_: None)
    monkeypatch.setattr(FocusedCheck, "patch", PATCH if patch else lambda *_, **__: "")
    SEEN.clear()
    report = root.parent / "report.json"
    report.unlink(missing_ok=True)
    code, out, err = run_cli(root, "check", "--index", "--lines", "--json-out", str(report))
    return code, out + err, report.read_text()


def counts(text: str) -> dict[str, Any]:
    """The check's `lines.focus` from its JSON, with what `watch` saw."""
    found: dict[str, Any] = {**json.loads(text)["lines"]["focus"], **SEEN}
    return found


def stage(root: Path, *files: tuple[str, str]) -> None:
    for path, text in files:
        write(root, path, text)
    git(root, "add", "-A")


def indexed(root: Path, monkeypatch: pytest.MonkeyPatch, *committed: tuple[str, str]) -> None:
    """The index built at a tree with `committed` in HEAD, and its lazy parts written by one lazy
    check of the finding: with none stored, that check installs every view, builds the symbol
    facts over the whole link, and its patch writes both."""
    if committed:
        stage(root, *committed)
        git(root, "commit", "-qm", "committed")
    stage(root, (PRICE_BADGE, CLEAN_BADGE))
    code, _, report = check(root, monkeypatch, lazy=True, patch=True)
    assert code == 0
    found = counts(report)
    assert (found["mode"], found["error"]) == ("first-run", ""), found
    stage(root, ONE_FINDING)
    code, text, report = check(root, monkeypatch, lazy=True, patch=True)
    assert code == 1, text
    found = counts(report)
    assert found["lazy"] == "bootstrap", found
    assert found["patched"] is True, found


def unpatched(text: str) -> str:
    """The JSON's text without `lines.focus.patch`, which only a check that patches fills."""
    found = json.loads(text)
    del found["lines"]["focus"]["patch"]
    return json.dumps(found, sort_keys=True)


def both(root: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The staged tree checked on the whole path with the index kept as it is, then on the lazy
    path, which patches it: both print the same, byte for byte, and their JSON differs only in
    what the patch did. Gives the lazy check's counts."""
    whole = check(root, monkeypatch, lazy=False, patch=False)
    assert "patched" not in SEEN, SEEN
    lazy = check(root, monkeypatch, lazy=True, patch=True)
    found = counts(lazy[2])
    assert lazy[:2] == whole[:2], (whole, lazy, found)
    assert unpatched(lazy[2]) == unpatched(whole[2]), (whole, lazy, found)
    assert (found["patched"], found["patch"]) == (True, "written"), found
    return found


def test_a_lazy_check_prints_what_the_whole_link_prints(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    indexed(repo, monkeypatch)
    stage(repo, (PRICE_BADGE, ONE_FINDING[1] + "\n\ndef label() -> str:\n    return 'price'\n"))
    found = both(repo, monkeypatch)
    assert found["lazy"] == "lazy", found
    assert 0 < found["view_files"], found
    # The commit's file at the blob the index already holds: not linked again, judged the same.
    found = both(repo, monkeypatch)
    assert found["lazy"] == "lazy", found
    stage(repo, (PRICE_BADGE, CLEAN_BADGE))
    found = both(repo, monkeypatch)
    assert found["lazy"] == "lazy", found


def test_a_stale_file_the_commit_does_not_read_judges_the_same(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    indexed(repo, monkeypatch)
    # HEAD moves past the index with a file no commit staged: stale, and nothing reads it.
    stage(repo, (SHARING, (repo / SHARING).read_text() + "\n# moved on\n"))
    git(repo, "commit", "-qm", "stale", "--", SHARING)
    stage(repo, (PRICE_BADGE, CLEAN_BADGE))
    found = both(repo, monkeypatch)
    assert found["lazy"] == "lazy", found
    assert found["stale_files"] >= 1, found
    assert found["refreshed"] == 0, found


def test_a_refreshed_file_the_commit_reads_judges_the_same(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    indexed(repo, monkeypatch)
    # HEAD moves past the index in a file the commit's file imports: the check refreshes it.
    stage(repo, (PRICING, (repo / PRICING).read_text() + "\n\ndef discount(entry_id: int) -> int:\n    return 0\n"))
    git(repo, "commit", "-qm", "refresh", "--", PRICING)
    stage(repo, (PRICE_BADGE, ONE_FINDING[1] + "\n\ndef label() -> str:\n    return 'price'\n"))
    found = both(repo, monkeypatch)
    assert found["lazy"] == "lazy", found
    assert found["refreshed"] >= 1, found


def test_a_class_the_commit_adds_or_drops_is_made_again_on_the_page(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    indexed(repo, monkeypatch)
    badge = ONE_FINDING[1] + "\n\nclass Badge(dict):\n    pass\n"
    stage(repo, (PRICE_BADGE, badge))
    found = both(repo, monkeypatch)
    assert found["lazy"] == "lazy", found
    assert found["symbol_page_written"] is True, found
    # The next check reads the page that patch wrote.
    stage(repo, (PRICE_BADGE, ONE_FINDING[1]))
    found = both(repo, monkeypatch)
    assert found["lazy"] == "lazy", found


def test_a_base_class_whose_bases_change_under_a_child_takes_the_whole_link(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    indexed(repo, monkeypatch, (BASE_FILE, BASE), (CHILD_FILE, CHILD))
    # The child is in the index, and the check does not link it: the page cannot make its row
    # again, so the check takes every view.
    stage(repo, (BASE_FILE, "class LazyBase(dict):\n    pass\n"))
    found = both(repo, monkeypatch)
    assert str(found["lazy"]).startswith("full: "), found
    # That check's patch wrote the page from the whole link: the next one opens it.
    stage(repo, (BASE_FILE, BASE))
    found = both(repo, monkeypatch)
    assert str(found["lazy"]).startswith(("lazy", "full: ")), found


@pytest.mark.parametrize("column", ["page", "owners", "links"])
@pytest.mark.parametrize("place", [0.05, 0.5, 0.95])
def test_a_damaged_symbol_page_is_absent(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    column: str,
    place: float,
) -> None:
    indexed(repo, monkeypatch, (BASE_FILE, BASE))
    with closing(sqlite3.connect(FocusedIndex().path)) as db, db:
        (body,) = db.execute(f"SELECT {column} FROM lazy").fetchone()
        at = int(len(body) * place)
        db.execute(f"UPDATE lazy SET {column}=?", (body[:at] + bytes([body[at] ^ 1]) + body[at + 1 :],))
    # A class whose bases change reads all three.
    stage(repo, (BASE_FILE, "class LazyBase(dict):\n    pass\n"))
    found = both(repo, monkeypatch)
    assert str(found["lazy"]).endswith("not open"), found
    # That check's patch wrote all three again.
    stage(repo, (BASE_FILE, BASE))
    found = both(repo, monkeypatch)
    assert found["lazy"] == "lazy", found
