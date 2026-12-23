"""The hook's quick check (docs/research/focused-design.md) on the model repository: the first check builds the
index and judges as the full hook does; the next ones judge the commit's files against it and give
the full hook's verdict on the staged lines. The full hook is the same command with the answer
stores off."""

from __future__ import annotations

import json
import sqlite3
import weakref
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from hoglint.cli import RunMemo, Runner
from hoglint.core.work import verifying
from hoglint.focused import (
    check,
    link as quick_link,
)
from hoglint.focused.check import FocusedCheck
from hoglint.focused.index import BuildLock, FocusedIndex, decode
from hoglint.focused.link import FocusedCapture, Relist
from hoglint.focused.loader_calls import LOADER_REASON
from hoglint.ledger.cache import change_store
from hoglint.ledger.envelope import Envelope
from hoglint.ledger.store import SummaryStore
from hoglint.native import answer_store, changes
from hoglint.native.answer_store import connect
from hoglint.packs.django.pack import DjangoPack, ModelStepItems, NoModels
from hoglint.rule_inputs import RuleInputs
from model_repo.test_hook_lines import (  # noqa: F401 - fixtures
    BAD_IMPORT,
    BOTH_KINDS,
    CLEAN_BADGE,
    PRICE_BADGE,
    base,
    commit,
    repo,
    touch_lines,
)
from model_repo.test_hook_output import EXCEPTION, LOADER, ONE_FINDING, SHELF_COUNTS, git, run, write
from model_repo.test_json_output import check_blocking, run_cli
from model_repo.test_unread_modules import FIRST, HANDOFF, NAMED, accept
from prove.staged import blocking

FINDING = "core-internals: posthog.api.price_badge names products.catalog.backend.logic.pricing.price_for"
# Why a quick check leaves a commit to a first run when it moves an input of a pack symbol fact.
MOVED_FACT = "a file that changes what a pack reads for its symbol facts ({})"


def hook(root: Path, focused: bool, monkeypatch: pytest.MonkeyPatch) -> tuple[int, str, dict[str, Any]]:
    """`hoglint check --index --lines --json-out` as the hook runs it in `root`, or as the full
    check with the answer stores off: the exit code, what it printed, and the JSON."""
    monkeypatch.setenv("HOGLINT_NO_ANSWER_CACHE", "" if focused else "1")
    report = root.parent / "report.json"
    code, out, err = run_cli(root, "check", "--index", "--lines", "--json-out", str(report))
    return code, out + err, json.loads(report.read_text())


def focus(report: dict[str, Any]) -> dict[str, Any]:
    """What the check did (`lines.focus`): its mode, why, and the quick check's counts."""
    found: dict[str, Any] = report["lines"]["focus"]
    return found


def mode(report: dict[str, Any]) -> tuple[str, str]:
    found = focus(report)
    return found["mode"], found["reason"]


def test_the_first_check_builds_the_index_and_the_next_one_is_focused(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    code, text, report = hook(repo, True, monkeypatch)
    assert code == 0, text
    assert mode(report) == ("first-run", "no index"), report
    assert focus(report)["error"] == "", report
    assert not report.get("focused"), report

    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    code, text, report = hook(repo, True, monkeypatch)
    assert code == 1, text
    assert FINDING in text, text
    assert report["focused"] is True, report
    assert mode(report) == ("quick", ""), report
    assert (focus(report)["commit_files"], focus(report)["dirty"], focus(report)["patch"]) == (1, 1, "written"), report
    # The patch put the commit's file into the index: checked again, it is not dirty.
    code, text, report = hook(repo, True, monkeypatch)
    assert code == 1, text
    assert (focus(report)["commit_files"], focus(report)["dirty"]) == (1, 0), report


def test_a_focused_check_gives_the_full_hooks_verdict(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    assert hook(repo, True, monkeypatch)[0] == 0
    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    full_code, full_text, _ = hook(repo, False, monkeypatch)
    focused_code, focused_text, report = hook(repo, True, monkeypatch)
    assert (focused_code, report["focused"]) == (full_code, True), (full_text, focused_text)
    assert (FINDING in focused_text) == (FINDING in full_text), (full_text, focused_text)

    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    code, text, report = hook(repo, True, monkeypatch)
    assert (code, report["focused"]) == (0, True), text


def test_a_quick_check_opens_no_coverage_input(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A quick check serves no coverage or inventory rule and runs no level, so it opens no
    coverage input. Its index key and its report are those of a quick check that opens them: with
    the patch off, both checks start from the same index."""
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    assert mode(hook(repo, True, monkeypatch)[2]) == ("first-run", "no index")
    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    monkeypatch.setattr(FocusedCheck, "patch", lambda *_, **__: "")
    keys: list[str] = []
    index_key = check.index_key

    def keyed(*args: Any) -> Any:
        key = index_key(*args)
        keys.append(key.digest)
        return key

    monkeypatch.setattr(check, "index_key", keyed)
    opened: list[str] = []
    open_coverage = RuleInputs.open_coverage

    def counted(config: Any, files: Any) -> Any:
        found = open_coverage(config, files)
        opened.extend(found)
        return found

    monkeypatch.setattr(RuleInputs, "open_coverage", staticmethod(counted))
    scoped = hook(repo, True, monkeypatch)
    assert mode(scoped[2]) == ("quick", ""), scoped[2]
    assert opened == []

    inputs = Runner.inputs

    def unscoped(self: Runner, *args: Any, scoped: bool = False) -> Any:
        return inputs(self, *args)

    monkeypatch.setattr(Runner, "inputs", unscoped)
    whole = hook(repo, True, monkeypatch)
    assert opened, "the model repository's policy names a coverage input"
    assert whole == scoped
    assert keys[0] == keys[1]


SHELF_TOTALS = "products/reports/backend/logic/shelf_totals.py"


def append(root: Path, path: str, text: str) -> None:
    write(root, path, (root / path).read_text() + text)


# Whether the focused check hands the commit to the full check: never for a rename whose staged
# lines hold no finding, always when they hold one, and for a new import when it is a finding,
# which then blocks the full hook too (None).
@pytest.mark.parametrize(
    ("change", "falls_back"),
    [
        (lambda root: None, False),
        (lambda root: append(root, SHELF_TOTALS, "# one more line\n"), False),
        # The first line is the import that holds the file's ledger lines; git still calls the
        # edited file a rename.
        (lambda root: touch_lines(root, SHELF_TOTALS, (1,)), True),
        (lambda root: append(root, SHELF_TOTALS, BAD_IMPORT), None),
    ],
    ids=["rename", "rename-and-edit", "rename-and-edit-a-ledger-line", "rename-and-new-import"],
)
def test_a_renamed_file_with_ledger_lines_gets_the_full_hooks_verdict(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[Path], None],
    falls_back: bool | None,
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    assert hook(repo, True, monkeypatch)[0] == 0
    git(repo, "mv", SHELF_COUNTS, SHELF_TOTALS)
    change(repo)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert focused_code == full_code, (full_text, focused_text)
    assert blocking(focused) == blocking(full), (full_text, focused_text)
    expected = full_code == 1 if falls_back is None else falls_back
    assert focus(focused)["mode"] == ("full" if expected else "quick"), focused
    if not expected:
        assert (focused_code, focused["focused"]) == (0, True), focused_text


def test_a_finding_an_over_recorded_ledger_line_pays_for_gets_the_full_hooks_verdict(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # HEAD's ledger records price_badge's finding, and HEAD's code no longer has it.
    write(repo, *ONE_FINDING)
    written = run(repo, repo.parent / "work-ledger", lambda c: c.check(False, True, False, True))
    assert written.startswith("exit 0"), written
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "a ledger line the code no longer has")
    write(repo, "posthog/api/badge_note.py", "NOTE = 'badge'\n")
    git(repo, "add", "-A")
    first = hook(repo, True, monkeypatch)[2]
    assert (focus(first)["mode"], focus(first)["error"]) == ("first-run", ""), first
    # The same coupling from another module of the package: its growth key is the stale line's.
    write(repo, "posthog/api/price_tag.py", ONE_FINDING[1])
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert focused_code == full_code, (full_text, focused_text)
    assert blocking(focused) == blocking(full), (full_text, focused_text)
    assert mode(focused) == ("full", "an over-recorded ledger line beside a row that blocks"), focused


def write_ledger(root: Path) -> None:
    """Writes the ledger of the working tree, as `check --write-ledger` does."""
    written = run(root, root.parent / "work-ledger", lambda c: c.check(False, True, False, True))
    assert written.startswith("exit 0"), written


def record_one_finding(root: Path, message: str) -> None:
    """Commits price_badge's finding with a ledger line that records it, without the hook."""
    write(root, *ONE_FINDING)
    write_ledger(root)
    git(root, "add", "-A")
    git(root, "commit", "-qm", message)


# The payer's file is stale either way: edited after the index was built, or added after it, as
# a pull brings files the index never saw. With `relisted`, the commit also imports a module the
# index never saw, so the first pass links again (`relist`) before the payer refresh.
@pytest.mark.parametrize(
    ("payer_in_index", "relisted"),
    [(True, False), (False, False), (False, True)],
    ids=["payer-file-edited", "payer-file-added", "payer-file-added-after-a-relist"],
)
def test_a_block_whose_payer_sits_in_a_stale_file_stays_focused(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    payer_in_index: bool,
    relisted: bool,
) -> None:
    if payer_in_index:
        record_one_finding(repo, "a recorded finding")
    write(repo, "posthog/api/badge_note.py", "NOTE = 'badge'\n")
    git(repo, "add", "-A")
    first = hook(repo, True, monkeypatch)[2]
    assert (focus(first)["mode"], focus(first)["error"]) == ("first-run", ""), first
    if payer_in_index:
        append(repo, ONE_FINDING[0], "# a note\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "an edit the index never saw")
    else:
        record_one_finding(repo, "a recorded finding in a file the index never saw")
    if relisted:
        write(repo, BADGE_FORMAT, BADGE_FORMAT_TEXT)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "a module the index never saw")
        write(
            repo,
            "posthog/api/badge_use.py",
            "from posthog.api.badge_format import format_badge" + BADGE_USE.format(call="format_badge"),
        )
    write(repo, "posthog/api/price_tag.py", ONE_FINDING[1])
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    relists: list[frozenset[str]] = []
    links: list[weakref.ref[Any]] = []
    alive: list[bool] = []
    build = FocusedCheck.build

    def spied(self: FocusedCheck, *args: Any) -> Any:
        alive.append(any(link() is not None for link in links))
        try:
            graph = build(self, *args)
        except Relist as relist:
            relists.append(relist.paths)
            raise
        links.append(weakref.ref(graph))
        return graph

    monkeypatch.setattr(FocusedCheck, "build", spied)
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert (focused_code, full_code) == (1, 1), (full_text, focused_text)
    assert blocking(focused) == blocking(full), (full_text, focused_text)
    # The second pass refreshed the payer's file, beside the module a relist linked.
    assert (focus(focused)["mode"], focus(focused)["refreshed"]) == ("quick", 2 if relisted else 1), focused
    assert bool(relists) == relisted, relists
    assert focused["focused"] is True, focused_text
    # The second pass links once the first pass's link is gone: else two links sit in memory.
    assert (len(links), alive[-1]) == (2, False), alive


SETTINGS = "posthog/settings/__init__.py"
PROBE = "posthog/hoglint_probe_thirteen.py"
PROBE_LOADER = (
    "from django.conf import settings\n"
    "from django.utils.module_loading import import_string\n\n"
    "VALUE = import_string(settings.HOGLINT_PROBE_THIRTEEN)\n"
)
PROBE_FINDING = (
    "core-internals",
    "products.legacy.backend.logic.labeler posthog.hoglint_probe_thirteen dotted-path",
    PROBE,
    4,
)
# Case RF05: core loads a product function by a setting's name, a finding the ledger records.
SHELF_SETTINGS = "posthog/api/shelf_settings.py"


def load_by_setting(root: Path) -> None:
    """Mutation 13 of the slip test: a setting names a product module, and a new core file loads
    it by that setting."""
    append(root, SETTINGS, '\nHOGLINT_PROBE_THIRTEEN = "products.legacy.backend.logic.labeler"\n')
    write(root, PROBE, PROBE_LOADER)


# The pack makes the dotted-path edge of a load by setting name, so the focused check leaves the
# commit to a first run: for a new load, which blocks, and for an edit of a file that holds one,
# whose recorded finding must not read as gone.
@pytest.mark.parametrize(
    ("change", "blocks"),
    [
        (load_by_setting, True),
        (lambda root: append(root, SHELF_SETTINGS, "# one more line\n"), False),
    ],
    ids=["new-load", "edit-beside-a-load"],
)
def test_a_load_by_setting_name_gets_the_full_hooks_verdict(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[Path], None],
    blocks: bool,
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    assert hook(repo, True, monkeypatch)[0] == 0
    change(repo)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert full_code == (1 if blocks else 0), full_text
    assert (PROBE_FINDING in blocking(full)[1]) == blocks, full_text
    assert focused_code == full_code, (full_text, focused_text)
    assert blocking(focused) == blocking(full), (full_text, focused_text)
    assert mode(focused) == ("first-run", LOADER_REASON), focused
    # The first run read the staged blob, so the same commit checked again needs no new index.
    again_code, again_text, again = hook(repo, True, monkeypatch)
    assert (again_code, blocking(again)) == (full_code, blocking(full)), (full_text, again_text)
    assert mode(again) == ("full", LOADER_REASON), again


SHELF_EXTRA = "posthog/api/shelf_extra.py"
SHELF_EXTRA_LOADER = (
    "from django.conf import settings\n"
    "from django.utils.module_loading import import_string\n\n\n"
    "def extra(shelf_id: int) -> str:\n    return import_string(settings.SHELF_EXTRA)(shelf_id)\n"
)
PRODUCT_LABEL = '"products.legacy.backend.logic.labeler.widget_label"'


def record_a_new_load(root: Path) -> None:
    """A core file loads a product function by the name of a new setting, and the ledger records
    the finding."""
    append(root, LOADED_SETTINGS, f"SHELF_EXTRA = {PRODUCT_LABEL}\n")
    write(root, SHELF_EXTRA, SHELF_EXTRA_LOADER)
    write_ledger(root)
    git(root, "add", "-A")


def read_the_load_from_a_stale_file(root: Path) -> None:
    """The load arrives without the hook, as a pull brings it, and the commit imports its file."""
    record_a_new_load(root)
    git(root, "commit", "-qm", "a load the index never saw")
    write(root, "posthog/api/shelf_reader.py", "from posthog.api.shelf_extra import extra\n\nEXTRA = extra(1)\n")
    git(root, "add", "-A")


@pytest.mark.parametrize(
    "add", [record_a_new_load, read_the_load_from_a_stale_file], ids=["staged", "in-a-refreshed-file"]
)
def test_a_setting_a_later_loader_call_names_is_known_to_the_next_checks(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    add: Callable[[Path], None],
) -> None:
    """A commit adds a loader call to a built index, and the next one changes only the setting it
    names, which moves the load's edge off its ledger line in a file that commit does not stage."""
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    assert hook(repo, True, monkeypatch)[0] == 0
    add(repo)
    # The staged case's new ledger line blocks until a person takes it, so only the mode counts here.
    report = hook(repo, True, monkeypatch)[2]
    git(repo, "commit", "-qm", "a loader call")
    settings = (repo / LOADED_SETTINGS).read_text()
    old = f"SHELF_EXTRA = {PRODUCT_LABEL}"
    assert old in settings
    write(repo, LOADED_SETTINGS, settings.replace(old, 'SHELF_EXTRA = "posthog.api.listed_later.shelf_total"'))
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    assert (full_code, blocking(full)[0]) == (1, [("ledger-stale", "")]), full_text
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert (focused_code, blocking(focused)) == (full_code, blocking(full)), (full_text, focused_text)
    assert mode(focused) == ("first-run", MOVED_FACT.format("settings")), focused
    assert mode(report) == ("first-run", LOADER_REASON), report


def test_a_fact_moved_beside_a_loader_call_the_index_holds_gets_a_first_run(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The commit's loader call needs no new index, and its new model does: without one the next
    commits read the model's facts from an index that lacks them."""
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    append(repo, SHELF_SETTINGS, "# one more line\n")
    git(repo, "add", "-A")
    assert mode(hook(repo, True, monkeypatch)[2])[0] == "first-run"
    add_model_and_use(repo)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert full_code == 1, full_text
    assert (focused_code, blocking(focused)) == (full_code, blocking(full)), (full_text, focused_text)
    assert mode(focused)[0] == "first-run", focused


def no_readers(*args: Any) -> Any:
    raise RuntimeError("a bug in the quick check")


PAYER_IN_DOUBT = "a stale payer of a row that blocks"


def payer_in_doubt(*args: Any) -> tuple[str, frozenset[str]]:
    return PAYER_IN_DOUBT, frozenset()


def one_finding(root: Path) -> None:
    write(root, *ONE_FINDING)


# A hand-off the pass asks for before its judgment and after it, and one from an error, whose
# traceback holds the pass's frames.
@pytest.mark.parametrize(
    ("change", "patched", "runs", "reason"),
    [
        (load_by_setting, None, "first-run", LOADER_REASON),
        (one_finding, ("moves_decide", payer_in_doubt), "full", PAYER_IN_DOUBT),
        (one_finding, ("offer_readers", no_readers), "full", "the quick check failed"),
    ],
    ids=["hand-off", "hand-off-after-the-judgment", "error"],
)
def test_a_hand_off_runs_once_the_quick_link_is_gone(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[Path], None],
    patched: tuple[str, Callable[..., Any]] | None,
    runs: str,
    reason: str,
) -> None:
    # A full check beside the quick link would hold two links in memory at once.
    links: list[weakref.ref[Any]] = []
    alive: list[bool] = []
    build = FocusedCheck.build

    def tracked_build(self: FocusedCheck, *args: Any) -> Any:
        graph = build(self, *args)
        links.append(weakref.ref(graph))
        return graph

    def spied(name: str) -> Callable[..., int]:
        run_check = getattr(FocusedCheck, name)

        def check_alone(self: FocusedCheck, *args: Any, **kwargs: Any) -> int:
            alive.append(any(link() is not None for link in links))
            return run_check(self, *args, **kwargs)

        return check_alone

    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    assert hook(repo, True, monkeypatch)[0] == 0
    change(repo)
    git(repo, "add", "-A")
    if patched is not None:
        monkeypatch.setattr(FocusedCheck, *patched)
    monkeypatch.setattr(FocusedCheck, "build", tracked_build)
    for name in ("full_check", "first_run"):
        monkeypatch.setattr(FocusedCheck, name, spied(name))
    report = hook(repo, True, monkeypatch)[2]
    assert mode(report) == (runs, reason), report
    assert (len(links), alive) == (1, [False])


CATALOG_API = "products/catalog/backend/facade/api.py"
BATCH_SQL = "products/batch_exports/backend/sql.py"


def export_entry_table(root: Path) -> None:
    """The catalog's export starts to hand out a constant that a core module imports past it
    (case PS14): that module's core-internals line goes stale, in a file the commit leaves alone."""
    append(root, CATALOG_API, "\nfrom products.catalog.backend.sql import ENTRY_TABLE_SQL as ENTRY_TABLE_SQL\n")


def drop_catalog_import(root: Path) -> None:
    """batch_exports drops its only import of catalog (case CY04): the cycle batch_exports ->
    catalog -> reports -> batch_exports breaks, and the line of its pair reports -> batch_exports
    sits in reports, a file the commit leaves alone."""
    write(root, BATCH_SQL, 'EXPORT_TABLE_SQL = "CREATE TABLE batch_export_runs (id Int64)"\n')


# Each shape is judged by another relation of the index: the offer readers, the stored cycle pairs.
STALE_ELSEWHERE = pytest.mark.parametrize(
    "change", [export_entry_table, drop_catalog_import], ids=["new-export", "broken-cycle"]
)


@STALE_ELSEWHERE
def test_a_ledger_line_the_commit_makes_stale_in_another_file_blocks_as_in_the_full_hook(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[Path], None],
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    assert hook(repo, True, monkeypatch)[0] == 0
    change(repo)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    assert full_code == 1, full_text
    assert "ledger-stale" in [kind for kind, _ in blocking(full)[0]], full_text
    # The second check is the retry of a blocked commit: it reads the index the first one patched.
    for _ in range(2):
        focused_code, focused_text, focused = hook(repo, True, monkeypatch)
        assert focused_code == full_code, (full_text, focused_text)
        assert blocking(focused) == blocking(full), (full_text, focused_text)
        assert mode(focused) == ("quick", ""), focused
        assert focused["focused"] is True, focused_text


@STALE_ELSEWHERE
def test_a_commit_that_also_drops_the_stale_line_passes_as_in_the_full_hook(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[Path], None],
) -> None:
    """The quick check that passes writes the counts it judged into the index. The same commit
    without the ledger's part leaves the line stale, and blocks as in the full hook."""
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    assert hook(repo, True, monkeypatch)[0] == 0
    change(repo)
    shrunk = run(repo, repo.parent / "work-shrink", lambda c: c.shrink_ledger())
    assert shrunk.startswith("exit 0"), shrunk
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert "ledger-stale" not in [kind for kind, _ in blocking(full)[0]], full_text
    assert focused_code == full_code, (full_text, focused_text)
    assert blocking(focused) == blocking(full), (full_text, focused_text)
    assert mode(focused) == ("quick", ""), focused

    git(repo, "checkout", "HEAD", "--", "hoglint.ledger")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    assert (full_code, blocking(full)[0]) == (1, [("ledger-stale", "")]), full_text
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert (focused_code, blocking(focused)) == (full_code, blocking(full)), (full_text, focused_text)


SCHEMA = "posthog/clickhouse/schema.py"


def test_a_changed_offer_read_by_a_stale_file_gets_the_full_hooks_verdict(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    assert hook(repo, True, monkeypatch)[0] == 0
    # A commit made without the hook: the index holds an older blob of the core module whose
    # core-internals line the new export makes stale.
    append(repo, SCHEMA, "# a note\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "an edit the index never saw")
    export_entry_table(repo)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert (focused_code, full_code) == (1, 1), (full_text, focused_text)
    assert blocking(focused) == blocking(full), (full_text, focused_text)
    assert mode(focused) == ("full", "a stale file whose ledger line a changed offer decides"), focused


BADGE_FORMAT = "posthog/api/badge_format.py"
BADGE_FORMAT_TEXT = "def format_badge(text: str) -> str:\n    return text\n"
BADGE_USE = "\n\ndef badge(entry_id: int) -> str:\n    return {call}(f'{{entry_id}} items')\n"


# A module that the staged tree adds outside the commit and the index never saw: an absolute
# import of it links it at its staged blob before the first round (`relist`); a relative one is
# not read, so its row only warns. The full hook resolves every form and passes.
@pytest.mark.parametrize(
    ("importer", "relisted"),
    [
        ("from posthog.api import badge_format" + BADGE_USE.format(call="badge_format.format_badge"), True),
        ("from posthog.api.badge_format import format_badge" + BADGE_USE.format(call="format_badge"), True),
        ("from .badge_format import format_badge" + BADGE_USE.format(call="format_badge"), False),
    ],
    ids=["from-package", "from-module", "relative"],
)
def test_an_import_of_a_module_the_index_lacks_gets_the_full_hooks_verdict(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    importer: str,
    relisted: bool,
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    assert hook(repo, True, monkeypatch)[0] == 0
    # A commit made without the hook: the index holds no entry of the new module.
    write(repo, BADGE_FORMAT, BADGE_FORMAT_TEXT)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "a module the index never saw")
    write(repo, PRICE_BADGE, importer)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert full_code == 0, full_text
    assert focused_code == full_code, (full_text, focused_text)
    assert blocking(focused) == blocking(full), (full_text, focused_text)
    assert mode(focused) == ("quick", ""), focused
    # A relisted module counts as refreshed; a module not read leaves a warning.
    assert focus(focused)["refreshed"] == (1 if relisted else 0), focused
    assert bool(focus(focused)["warnings"]) == (not relisted), focused
    assert focused["focused"] is True, focused_text
    # The full report names the row that only warns as one that does not block.
    code, printed, _ = run_cli(repo, "check", "--index", "--lines", "--json")
    whole = json.loads(printed)
    assert (code, mode(whole)) == (0, ("quick", "")), whole
    assert whole["lines"]["focus"]["warnings"] == focus(focused)["warnings"], whole
    check_blocking(whole)
    assert {row["staged"] for row in whole["findings"]} == (set() if relisted else {True}), whole


PRESET = "tools/hoglint/presets/posthog.toml"
CORE_GROWTH_KEY = 'growth_key    = ["dst.symbol", "edge.kind", "src.package", "src.testcode"]'


def test_a_commit_that_changes_a_growth_key_gets_the_full_hooks_verdict(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    assert hook(repo, True, monkeypatch)[0] == 0
    text = (repo / PRESET).read_text()
    assert text.count(CORE_GROWTH_KEY) == 1
    write(repo, PRESET, text.replace(CORE_GROWTH_KEY, 'growth_key    = ["dst.symbol", "edge.kind", "src.testcode"]'))
    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert focused_code == full_code, (full_text, focused_text)
    assert blocking(focused) == blocking(full), (full_text, focused_text)
    # The staged policy has no index yet, so the first run builds one under it.
    assert mode(focused) == ("first-run", "no index"), focused
    # A retry finds that index, and still runs the full check: HEAD's ledger is keyed by the old
    # policy (`stages_policy`).
    again_code, again_text, again = hook(repo, True, monkeypatch)
    assert (again_code, blocking(again)) == (full_code, blocking(full)), (full_text, again_text)
    assert mode(again) == ("full", "a staged policy file"), again


def test_a_failed_index_build_sends_the_next_checks_to_the_full_check(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A change store too small for any root: the first run cannot build the index.
    monkeypatch.setattr("hoglint.native.answer_store.MAX_DATABASE", 200_000)
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    code, _, first = hook(repo, True, monkeypatch)
    assert code == 0
    assert mode(first) == ("first-run", "no index"), first
    assert focus(first)["error"], first
    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert (focused_code, full_code) == (1, 1), (full_text, focused_text)
    assert blocking(focused) == blocking(full), (full_text, focused_text)
    assert focus(focused)["mode"] == "full", focused
    assert focus(focused)["reason"].startswith("an earlier failure of this index: "), focused


def test_a_first_run_that_finds_the_change_store_locked_leaves_the_next_check_a_first_run(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Another worktree's save holds the change store's write lock for longer than a writer waits.
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    with connect(change_store()) as db:
        db.execute("BEGIN IMMEDIATE")
        code, text, first = hook(repo, True, monkeypatch)
        db.rollback()
    assert code == 0, text
    assert mode(first) == ("first-run", "no index"), first
    assert "locked" in focus(first)["error"], first
    code, text, again = hook(repo, True, monkeypatch)
    assert code == 0, text
    assert mode(again) == ("first-run", "no index"), again
    assert focus(again)["error"] == "", again


def test_a_retry_of_a_commit_a_first_run_blocked_blocks_too(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The commit makes a ledger line stale. The first run blocks it and builds the index from the
    # staged tree, so the index holds the staged blob's counts, never HEAD's, for the commit's file.
    write(repo, SHELF_COUNTS, "def shelves_in_report(team_id: int) -> int:\n    return 0\n")
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    first_code, first_text, first = hook(repo, True, monkeypatch)
    assert mode(first)[0] == "first-run", first
    assert (first_code, blocking(first)) == (full_code, blocking(full)), (full_text, first_text)
    code, text, again = hook(repo, True, monkeypatch)
    assert (code, blocking(again)) == (full_code, blocking(full)), (full_text, text)
    assert mode(again) == ("full", UNKNOWN_AT_HEAD), again


BADGE_NOTE = "posthog/api/badge_note.py"
COMPUTED_IMPORT = "\n\ndef load(name: str) -> object:\n    return importlib.import_module(name)\n"
UNKNOWN_ORIGIN = "an unknown on a staged line of a file whose HEAD blob the index never judged"


def test_a_computed_import_a_first_run_blocked_blocks_again(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first run builds the index from the staged tree, so nothing in it says that HEAD's
    version of the file lacks the unknown."""
    write(repo, BADGE_NOTE, "import importlib\n")
    commit(repo, "the setup")
    append(repo, BADGE_NOTE, COMPUTED_IMPORT)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    first_code, first_text, first = hook(repo, True, monkeypatch)
    assert mode(first)[0] == "first-run", first
    assert (first_code, full_code, blocking(first)) == (2, 2, blocking(full)), (full_text, first_text)
    again_code, again_text, again = hook(repo, True, monkeypatch)
    assert (again_code, blocking(again)) == (full_code, blocking(full)), (full_text, again_text)
    assert mode(again) == ("full", UNKNOWN_ORIGIN), again


# A pull changed the commit's file after the index was built. The unknown is the commit's own, or
# one HEAD had: on the line the commit edits, or on another line, which the commit does not own.
@pytest.mark.parametrize(
    ("pulled", "change", "code", "runs"),
    [
        ("\nLABEL = 'badge'\n", lambda root: append(root, BADGE_NOTE, COMPUTED_IMPORT), 2, ("full", UNKNOWN_ORIGIN)),
        (COMPUTED_IMPORT, lambda root: touch_lines(root, BADGE_NOTE, (5,)), 0, ("full", UNKNOWN_ORIGIN)),
        (COMPUTED_IMPORT, lambda root: append(root, BADGE_NOTE, "\n\nLABEL = 'badge'\n"), 0, ("quick", "")),
    ],
    ids=["new", "edited-line-of-an-old-one", "beside-an-old-one"],
)
def test_a_computed_import_in_a_file_a_pull_changed_gets_the_full_hooks_verdict(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    pulled: str,
    change: Callable[[Path], None],
    code: int,
    runs: tuple[str, str],
) -> None:
    write(repo, BADGE_NOTE, "import importlib\n")
    commit(repo, "the setup")
    assert mode(hook(repo, True, monkeypatch)[2])[0] == "first-run"
    append(repo, BADGE_NOTE, pulled)
    commit(repo, "an edit the index never saw")
    change(repo)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert full_code == code, full_text
    assert (focused_code, blocking(focused)) == (full_code, blocking(full)), (full_text, focused_text)
    assert mode(focused) == runs, focused


def test_a_first_run_with_a_failed_producer_names_why_it_builds_no_index(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # As where the project's Python lacks the framework the models subclass: the model step
    # fails, the run is incomplete and records no root.
    def no_models(_: ModelStepItems) -> Any:
        raise NoModels("no first-party model found")

    monkeypatch.setattr(ModelStepItems, "finish", no_models)
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    report = hook(repo, True, monkeypatch)[2]
    assert mode(report)[0] == "first-run", report
    assert focus(report)["error"] == "no root was published: incomplete (extractor failed)", report


def test_a_quick_check_that_fails_sends_only_this_check_to_the_full_check(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    assert hook(repo, True, monkeypatch)[0] == 0
    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)

    def broken(*args: Any) -> None:
        raise RuntimeError("a bug in the quick check")

    with monkeypatch.context() as patch:
        patch.setattr(FocusedCheck, "build", broken)
        code, text, report = hook(repo, True, monkeypatch)
    assert (code, blocking(report)) == (full_code, blocking(full)), (full_text, text)
    error = "RuntimeError: a bug in the quick check"
    assert focus(report) == {"mode": "full", "reason": "the quick check failed", "error": error}, report
    # No backoff: the next check of the key is quick again.
    code, text, report = hook(repo, True, monkeypatch)
    assert (code, blocking(report)) == (full_code, blocking(full)), (full_text, text)
    assert mode(report) == ("quick", ""), report


def test_a_check_while_another_builds_the_index_runs_the_full_check(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    full_code, _, full = hook(repo, False, monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(BuildLock, "take", lambda self: False)
        code, text, report = hook(repo, True, monkeypatch)
    assert (code, blocking(report)) == (full_code, blocking(full)), text
    assert mode(report) == ("full", "another check is building the index"), report
    assert mode(hook(repo, True, monkeypatch)[2]) == ("first-run", "no index")


ASSIGN = '[[assign]]\nmatch = "posthog/api/view_base.py"\nset   = { request_seed = true }\n'


def test_a_rule_change_pays_one_first_run(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    assert hook(repo, True, monkeypatch)[0] == 0
    # A rule changes in a commit the hook never saw, as a pull brings one.
    text = (repo / PRESET).read_text()
    write(repo, PRESET, text.replace(CORE_GROWTH_KEY, 'growth_key    = ["dst.symbol", "edge.kind", "src.testcode"]'))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "a rule changed without the hook")
    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert focused_code == full_code, (full_text, focused_text)
    assert blocking(focused) == blocking(full), (full_text, focused_text)
    # The policy is part of the index key, so the new policy has no index yet.
    assert mode(focused) == ("first-run", "no index"), focused
    assert mode(hook(repo, True, monkeypatch)[2])[0] == "quick"


def test_a_label_change_pays_one_first_run(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    assert hook(repo, True, monkeypatch)[0] == 0
    append(repo, "hoglint.toml", "\n" + ASSIGN)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "a label changed without the hook")
    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert focused_code == full_code, (full_text, focused_text)
    assert blocking(focused) == blocking(full), (full_text, focused_text)
    assert mode(focused) == ("first-run", "no index"), focused


BADGE_IMPORTS = "policy/badge_imports.toml"
# An inventory whose classification file the config names by its path only. It selects no edge
# of the model repository, so it adds no finding.
BADGE_IMPORTS_RULE = (
    "\n[rules.badge-imports]\n"
    'primitive  = "inventory"\n'
    'kinds      = ["import"]\n'
    "select     = \"src.module == 'posthog.api.no_such_module'\"\n"
    f'classify   = "{BADGE_IMPORTS}"\n'
    'identity   = "module-pair"\n'
    'growth_key = ["src.module"]\n'
)


def test_a_change_to_a_classify_file_pays_one_first_run(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    append(repo, "hoglint.toml", BADGE_IMPORTS_RULE)
    write(repo, BADGE_IMPORTS, "entry = []\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "a rule with a classification file")
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    assert hook(repo, True, monkeypatch)[0] == 0
    append(repo, BADGE_IMPORTS, "# reviewed\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "a classification changed without the hook")
    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert (focused_code, blocking(focused)) == (full_code, blocking(full)), (full_text, focused_text)
    # The index's rows were judged under the old classification, so the new one has no index yet.
    assert mode(focused) == ("first-run", "no index"), focused


CORE_INTERNALS_WHY = "why           = \"Core code that uses a product's internals"


def test_a_change_to_a_rules_words_keeps_the_index(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    assert hook(repo, True, monkeypatch)[0] == 0
    text = (repo / PRESET).read_text()
    assert text.count(CORE_INTERNALS_WHY) == 1
    write(
        repo,
        PRESET,
        text.replace(CORE_INTERNALS_WHY, "why           = \"Reworded: core code that uses a product's internals"),
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "a rule's words changed without the hook")
    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert (focused_code, blocking(focused)) == (full_code, blocking(full)), (full_text, focused_text)
    assert mode(focused) == ("quick", ""), focused


def test_worktrees_on_two_policies_keep_one_index_each(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # With a checkout's count bound at one root, an index's patch would evict the other index's
    # root, which sits under the same clone: the count bound does not hold for the clone's indexes.
    monkeypatch.setattr(answer_store, "KEEP", 1)
    # Two worktrees of one clone, on two policies, as worktrees on different master commits are.
    other = repo.parent / "other"
    git(repo, "worktree", "add", "-q", "-b", "other", str(other))
    append(other, "hoglint.toml", "\n" + ASSIGN)
    git(other, "add", "-A")
    git(other, "commit", "-qm", "another policy")
    for root in (repo, other):
        write(root, PRICE_BADGE, CLEAN_BADGE)
        git(root, "add", "-A")
        code, text, report = hook(root, True, monkeypatch)
        assert code == 0, text
        assert mode(report) == ("first-run", "no index"), report
    for change, expected in ((ONE_FINDING, 1), ((PRICE_BADGE, CLEAN_BADGE), 0)):
        for root in (repo, other):
            write(root, *change)
            git(root, "add", "-A")
            code, text, report = hook(root, True, monkeypatch)
            assert code == expected, text
            assert mode(report) == ("quick", ""), report


PRICING = "products/catalog/backend/logic/pricing.py"


def test_an_old_index_is_rebuilt(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    assert hook(repo, True, monkeypatch)[0] == 0
    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    monkeypatch.setattr(check, "MAX_AGE_SECONDS", -1)
    code, text, report = hook(repo, True, monkeypatch)
    assert code == 1, text
    assert mode(report) == ("first-run", "the index is older than 7 days"), report


def test_a_commit_that_reaches_the_refresh_cap_rebuilds_the_index(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    assert hook(repo, True, monkeypatch)[0] == 0
    # HEAD moves past the index in a file the commit's file imports: a stale read to refresh.
    append(repo, PRICING, "\n\ndef discount(entry_id: int) -> int:\n    return 0\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "an edit the index never saw")
    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    init = FocusedCapture.__init__

    def no_room(self: FocusedCapture, *args: Any, **kwargs: Any) -> None:
        init(self, *args, **kwargs)
        self.refresh_cap = 0

    with monkeypatch.context() as patch:
        patch.setattr(FocusedCapture, "__init__", no_room)
        focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert focused_code == full_code, (full_text, focused_text)
    assert blocking(focused) == blocking(full), (full_text, focused_text)
    assert mode(focused) == ("first-run", "the refresh cap"), focused


def test_a_corrupt_index_costs_one_first_run(
    repo: Path,  # noqa: F811 - the fixture
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "own-cache"))
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    assert hook(repo, True, monkeypatch)[0] == 0
    sidecar = FocusedIndex().path
    for suffix in ("-wal", "-shm"):
        Path(str(sidecar) + suffix).unlink(missing_ok=True)
    sidecar.write_bytes(b"not a database " * 512)
    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    code, text, report = hook(repo, True, monkeypatch)
    assert (code, blocking(report)) == (full_code, blocking(full)), (full_text, text)
    assert mode(report) == ("first-run", "index unusable: the index store was corrupt, so it was deleted"), report
    assert mode(hook(repo, True, monkeypatch)[2]) == ("quick", "")


def a_first_run_holds_the_index(root: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[int, str, dict[str, Any]]:
    """Another worktree's first run holds the index's write lock while it writes its index."""
    with FocusedIndex().connect() as db:
        db.execute("BEGIN IMMEDIATE")
        found = hook(root, True, monkeypatch)
        db.rollback()
    return found


def the_change_store_refuses_the_root(root: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[int, str, dict[str, Any]]:
    """The change store refuses the patch's root before anything in it moves."""

    def refused(*args: Any, **kwargs: Any) -> None:
        raise sqlite3.IntegrityError("UNIQUE constraint failed: pages.digest")

    with monkeypatch.context() as patch:
        patch.setattr(check, "publish", refused)
        return hook(root, True, monkeypatch)


@pytest.mark.parametrize(
    ("block", "outcome"),
    [
        (a_first_run_holds_the_index, "gave up: database is locked"),
        (the_change_store_refuses_the_root, "error: IntegrityError"),
    ],
    ids=["locked", "error"],
)
def test_a_patch_that_gives_up_or_fails_leaves_the_index_whole_and_says_so(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    block: Callable[[Path, pytest.MonkeyPatch], tuple[int, str, dict[str, Any]]],
    outcome: str,
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    assert hook(repo, True, monkeypatch)[0] == 0
    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    code, text, report = block(repo, monkeypatch)
    assert (code, mode(report), focus(report)["patch"]) == (1, ("quick", ""), outcome), text
    # The patch stopped before the change store moved: no torn pair, so the next check is quick
    # and links the commit's file again.
    code, text, report = hook(repo, True, monkeypatch)
    assert (code, mode(report), focus(report)["patch"]) == (1, ("quick", ""), "written"), text
    assert (focus(report)["commit_files"], focus(report)["dirty"]) == (1, 1), report


WIDGET_USE = "\n\ndef send_widget(widget: Widget) -> int:\n    return 0\n"


def add_model_and_use(root: Path) -> None:
    """A new model, and a framework package that takes it: an orm-independent finding the full
    check sees only through the pack's facts of the new class."""
    write(
        root,
        "posthog/models/widget.py",
        "from django.db import models\n\n\nclass Widget(models.Model):\n    name = models.CharField(max_length=20)\n",
    )
    append(root, "posthog/egress/client.py", "from posthog.models.widget import Widget" + WIDGET_USE)


def make_model_abstract(root: Path) -> None:
    """An existing model becomes abstract, which the `model` kind leaves out."""
    append(root, "posthog/models/project.py", "\n    class Meta:\n        abstract = True\n")


# The symbol test's cases. Each writes its files before the first run (`setup`) and then makes the
# commit (`change`). The pack reads models only under the top-level packages of the installed apps,
# so `scan_common` installs an app in `common`; a model elsewhere in `common` is in no app, and gets
# a fact only from a `Meta.app_label` or by being abstract.
RECORD_USE = "from common.record import Record\n\n\ndef send_record(record: Record) -> int:\n    return 0\n"
RECORD = "from common import Recordable\n\n\nclass Record(Recordable):\n    pass\n"
STORED_RECORD = (
    "from django.db import models\n\n\nclass StoredRecord(models.Model):\n"
    '    class Meta:\n        abstract = True\n        app_label = "posthog"\n'
)
RECORDABLE_STORED = "from common.stored import StoredRecord as Recordable\n"
TEST_BASE = "posthog/test/base.py"
# The settings a core file loads by name (`import_string(settings.SHELF_LABELER)`).
LOADED_SETTINGS = "posthog/settings/loaders.py"


def nothing(root: Path) -> None:
    return None


def install_app(root: Path, entry: str) -> None:
    settings = (root / "posthog/settings/web.py").read_text()
    write(root, "posthog/settings/web.py", settings.replace('    "posthog",\n', f'    "posthog",\n    "{entry}",\n'))


def scan_common(root: Path) -> None:
    write(root, "common/widgets/__init__.py", "")
    install_app(root, "common.widgets")


def plain_mixin(root: Path) -> None:
    """A model outside every app whose plain mixin holds no `Meta`: it has no fact."""
    scan_common(root)
    write(root, "common/labelled.py", "class Labelled:\n    pass\n")
    write(
        root,
        "common/record.py",
        "from django.db import models\n\nfrom common.labelled import Labelled\n\n\n"
        "class Record(Labelled, models.Model):\n    pass\n",
    )


def mixin_meta_gives_an_app_label(root: Path) -> None:
    """The mixin's `Meta` names an app: the model inherits it and gets a fact."""
    write(root, "common/labelled.py", 'class Labelled:\n    class Meta:\n        app_label = "posthog"\n')
    append(root, "posthog/egress/client.py", RECORD_USE)


def proxy_under_an_alias(root: Path) -> None:
    """A new model written under an alias of its base, which no model class is written with."""
    append(
        root,
        "posthog/egress/client.py",
        "from posthog.models.project import Project as ProjectRow\n\n\n"
        "class ArchivedProject(ProjectRow):\n    class Meta:\n        proxy = True\n\n\n"
        "def send_archived(project: ArchivedProject) -> int:\n    return 0\n",
    )


def stars_before_the_name(root: Path) -> None:
    """`common` takes `Recordable` from its second star import; the first does not bind it."""
    scan_common(root)
    write(root, "common/__init__.py", "from common.first import *\nfrom common.second import *\n")
    write(root, "common/first.py", "LIMIT = 1\n")
    write(root, "common/second.py", "class Recordable:\n    pass\n")
    write(root, "common/stored.py", STORED_RECORD)
    write(root, "common/record.py", RECORD)


def first_star_binds_the_name(root: Path) -> None:
    """The first star import now binds `Recordable` to an abstract model: `Record` becomes one."""
    write(root, "common/first.py", RECORDABLE_STORED + "\nLIMIT = 1\n")
    append(root, "posthog/egress/client.py", RECORD_USE)


def app_named_by_a_mixin(root: Path) -> None:
    """An installed app whose `AppConfig` takes its `name` from a plain class, a name that matches
    no package: the app's model has no fact."""
    write(root, "common/apps_base.py", 'class AppNamed:\n    name = "common.elsewhere"\n')
    write(root, "common/widgets/__init__.py", "")
    write(
        root,
        "common/widgets/apps.py",
        "from django.apps import AppConfig\n\nfrom common.apps_base import AppNamed\n\n\n"
        "class WidgetsConfig(AppNamed, AppConfig):\n    pass\n",
    )
    write(root, "common/widgets/models.py", "from django.db import models\n\n\nclass Gadget(models.Model):\n    pass\n")
    install_app(root, "common.widgets")


def mixin_names_the_app(root: Path) -> None:
    write(root, "common/apps_base.py", 'class AppNamed:\n    name = "common.widgets"\n')
    append(
        root,
        "posthog/egress/client.py",
        "from common.widgets.models import Gadget\n\n\ndef send_gadget(gadget: Gadget) -> int:\n    return 0\n",
    )


def gadget_outside_every_app(root: Path) -> None:
    """A model in a package no installed app scans: it has no fact."""
    write(root, "common/widgets/__init__.py", "")
    write(root, "common/widgets/models.py", "from django.db import models\n\n\nclass Gadget(models.Model):\n    pass\n")


def install_the_gadget_app(root: Path) -> None:
    install_app(root, "common.widgets")
    append(
        root,
        "posthog/egress/client.py",
        "from common.widgets.models import Gadget\n\n\ndef send_gadget(gadget: Gadget) -> int:\n    return 0\n",
    )


def labelled_record(root: Path) -> None:
    """A model outside every app that takes its app label from a plain mixin's `Meta`."""
    plain_mixin(root)
    write(root, "common/labelled.py", 'class Labelled:\n    class Meta:\n        app_label = "posthog"\n')


def delete_the_mixin_file(root: Path) -> None:
    (root / "common/labelled.py").unlink()


def rebind_a_model_name(root: Path) -> None:
    """The model's own name is bound again after its class: the class is no longer located."""
    append(root, "posthog/models/project.py", "\n\nfrom posthog.models.team import Team as Project  # noqa: E402\n")


def add_a_field(root: Path) -> None:
    append(root, "posthog/models/project.py", "    size = models.IntegerField()\n")


def add_a_name_field(root: Path) -> None:
    """A field named as an app config attribute: no app config reads a model's attributes."""
    append(root, "posthog/models/feature_flag.py", "    name = models.CharField(max_length=200)\n")


def edit_settings_outside_installed_apps(root: Path) -> None:
    append(root, "posthog/settings/web.py", "\nCACHE_TTL = 5\n")


def import_into_a_model_file(root: Path) -> None:
    write(root, "posthog/models/project.py", "import json\n" + (root / "posthog/models/project.py").read_text())


def a_test_base_class(root: Path) -> None:
    write(root, TEST_BASE, "class APIBaseTest:\n    pass\n")
    write(
        root,
        "posthog/test/test_widget_api.py",
        "from posthog.test.base import APIBaseTest\n\n\nclass TestWidgetApi(APIBaseTest):\n    pass\n",
    )


def helper_above_the_test_base(root: Path) -> None:
    write(root, TEST_BASE, "def helper() -> int:\n    return 0\n\n\n" + (root / TEST_BASE).read_text())


LAZY_BASES = "posthog/lazy_bases.py"
LAZY_RECORD_USE = (
    "from posthog.models.lazy_record import LazyRecord\n\n\ndef send_lazy(record: LazyRecord) -> int:\n    return 0\n"
)


def lazy_map(rows: dict[str, str]) -> str:
    return f"_LAZY = {rows!r}\n\n\ndef __getattr__(name):\n    raise AttributeError(name)\n"


def a_base_behind_a_lazy_map(root: Path) -> None:
    """A class takes its base from a PEP 562 lazy map, whose row names a plain class: the class has
    no fact. A module beside it binds the same name to an abstract model."""
    write(root, "common/plain.py", "class Recordable:\n    pass\n\n\nclass Labelled:\n    pass\n")
    write(root, "common/stored.py", STORED_RECORD)
    write(root, "common/recordable_model.py", RECORDABLE_STORED)
    write(root, LAZY_BASES, lazy_map({"Recordable": "common.plain"}))
    write(
        root,
        "posthog/models/lazy_record.py",
        "from posthog.lazy_bases import Recordable\n\n\nclass LazyRecord(Recordable):\n    pass\n",
    )


def add_an_unrelated_lazy_row(root: Path) -> None:
    write(root, LAZY_BASES, lazy_map({"Recordable": "common.plain", "Labelled": "common.plain"}))


def retarget_the_lazy_row(root: Path) -> None:
    """The row the base reads now names the abstract model, which makes the class a model."""
    write(root, LAZY_BASES, lazy_map({"Recordable": "common.recordable_model"}))
    append(root, "posthog/egress/client.py", LAZY_RECORD_USE)


# Each case: the files before the first run, the commit, and whether the commit moves a pack
# symbol fact, which only a first run can see.
SYMBOL_CASES = {
    "new-model": (nothing, add_model_and_use, True),
    "abstract-model": (nothing, make_model_abstract, True),
    "plain-mixin-meta": (plain_mixin, mixin_meta_gives_an_app_label, True),
    "alias": (nothing, proxy_under_an_alias, True),
    "star-probe": (stars_before_the_name, first_star_binds_the_name, True),
    "app-config-name-from-a-mixin": (app_named_by_a_mixin, mixin_names_the_app, True),
    "installed-apps": (gadget_outside_every_app, install_the_gadget_app, True),
    "deleted-mixin-file": (labelled_record, delete_the_mixin_file, True),
    "own-name-bound-again": (nothing, rebind_a_model_name, True),
    "lazy-row-retargeted": (a_base_behind_a_lazy_map, retarget_the_lazy_row, True),
    "field": (nothing, add_a_field, False),
    "name-field": (nothing, add_a_name_field, False),
    "settings-outside-installed-apps": (nothing, edit_settings_outside_installed_apps, False),
    "import-into-a-model-file": (nothing, import_into_a_model_file, False),
    "helper-above-a-test-base": (a_test_base_class, helper_above_the_test_base, False),
    "unrelated-lazy-row": (a_base_behind_a_lazy_map, add_an_unrelated_lazy_row, False),
}


@pytest.mark.parametrize(("setup", "change", "moves"), list(SYMBOL_CASES.values()), ids=list(SYMBOL_CASES))
def test_a_commit_that_may_move_a_pack_symbol_fact_gets_a_first_run(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    setup: Callable[[Path], None],
    change: Callable[[Path], None],
    moves: bool,
) -> None:
    # The setup is committed, so the commit stages only the change: a deleted file is the
    # commit's, not a stale file the check reads at the index's blob.
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    setup(repo)
    commit(repo, "the setup")
    built = hook(repo, True, monkeypatch)[2]
    assert (mode(built)[0], focus(built)["error"]) == ("first-run", ""), built
    change(repo)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert focused_code == full_code, (full_text, focused_text)
    assert blocking(focused) == blocking(full), (full_text, focused_text)
    assert mode(focused)[0] == ("first-run" if moves else "quick"), focused
    # The first run read the staged blobs, so the same commit checked again stays quick.
    again_code, again_text, again = hook(repo, True, monkeypatch)
    assert (again_code, blocking(again)) == (full_code, blocking(full)), (full_text, again_text)
    assert mode(again)[0] == "quick", again


def move_a_loaded_setting_off_its_ledgered_target(root: Path) -> None:
    """A core file loads `SHELF_LABELER` by name. The setting leaves the ledgered product function
    for core code, so the ledger line of the load goes stale in a file the commit does not stage."""
    text = (root / LOADED_SETTINGS).read_text()
    old = 'SHELF_LABELER = "products.legacy.backend.logic.labeler.widget_label"'
    assert old in text
    write(root, LOADED_SETTINGS, text.replace(old, 'SHELF_LABELER = "posthog.api.listed_later.shelf_total"'))


LABELER = "products/legacy/backend/logic/labeler.py"
OTHER_LABELER = "products/legacy/backend/logic/other.py"


def a_second_labeler(root: Path) -> None:
    write(root, OTHER_LABELER, "def widget_label(widget_id: int) -> str:\n    return ''\n")


def re_export_the_loaded_target(root: Path) -> None:
    """The setting keeps its value, and the function it names now comes from another module, so
    the load's edge reaches another origin and its ledger line goes stale."""
    write(root, LABELER, "from products.legacy.backend.logic.other import widget_label\n")


# A load by setting name makes an edge in the caller's file from what the setting's value names:
# a commit may move it from the settings module or from the module the value names.
@pytest.mark.parametrize(
    ("setup", "change", "part"),
    [
        (nothing, move_a_loaded_setting_off_its_ledgered_target, "settings"),
        (a_second_labeler, re_export_the_loaded_target, "bindings"),
    ],
    ids=["setting-value", "target-module"],
)
def test_a_loaded_setting_moved_off_its_ledgered_target_gets_a_first_run(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    setup: Callable[[Path], None],
    change: Callable[[Path], None],
    part: str,
) -> None:
    """The load's edge sits in a file the commit does not stage, and only the pack makes it."""
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    setup(repo)
    commit(repo, "the setup")
    built = hook(repo, True, monkeypatch)[2]
    assert (mode(built)[0], focus(built)["error"]) == ("first-run", ""), built
    change(repo)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    assert (full_code, blocking(full)[0]) == (1, [("ledger-stale", "")]), full_text
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert (focused_code, blocking(focused)) == (full_code, blocking(full)), (full_text, focused_text)
    assert mode(focused) == ("first-run", MOVED_FACT.format(part)), focused


RULE_MODELS = "products/access_control/backend/models.py"
RULE_MIGRATIONS = "products/access_control/backend/migrations"


def relate_to(root: Path, target: str) -> None:
    """A foundation product's model relates to the model a setting names."""
    text = "from django.conf import settings\n" + (root / RULE_MODELS).read_text()
    owner = f'    owner = models.ForeignKey({target}, on_delete=models.CASCADE, related_name="+")\n'
    write(root, RULE_MODELS, text + owner)


def relate_through_a_proxy(root: Path) -> None:
    """The model names the setting through a package's settings object, as `[django]
    settings_proxies` declares it."""
    config = (root / "hoglint.toml").read_text()
    assert "[django]\n" in config
    proxies = '[django]\nsettings_proxies = { settings = "PROVIDER_" }\n'
    write(root, "hoglint.toml", config.replace("[django]\n", proxies))
    relate_to(root, "settings.OWNER_MODEL")


# No rule of the preset that a quick check judges reads migration edges: this one does.
MIGRATION_RULE = (
    "\n[rules.foundation-migrations]\n"
    'primitive     = "edge"\n'
    'kinds         = ["import", "migration-parent"]\n'
    "from          = \"src.role == 'foundation'\"\n"
    "deny          = \"dst.role == 'feature'\"\n"
    'on_unresolved = "incomplete"\n'
    'identity      = "module-pair"\n'
    'growth_key    = ["src.module"]\n'
)


def migrate_after(root: Path, setting: str) -> None:
    """A foundation product's migration depends on the app of the model a setting names."""
    append(root, PRESET, MIGRATION_RULE)
    write(root, f"{RULE_MIGRATIONS}/__init__.py", "")
    write(
        root,
        f"{RULE_MIGRATIONS}/0001_initial.py",
        "from django.conf import settings\nfrom django.db import migrations\n\n\n"
        "class Migration(migrations.Migration):\n"
        f"    dependencies = [migrations.swappable_dependency({setting})]\n",
    )


# The pack reads a setting by name for the target of a relation, on its own or through a proxy, and
# for a migration's swappable dependency. Its edges sit in the model's and the migration's file.
@pytest.mark.parametrize(
    ("setting", "setup", "rule"),
    [
        ("AUTH_USER_MODEL", lambda root: relate_to(root, "settings.AUTH_USER_MODEL"), "foundation-direction"),
        ("PROVIDER_OWNER_MODEL", relate_through_a_proxy, "foundation-direction"),
        ("AUTH_USER_MODEL", lambda root: migrate_after(root, "settings.AUTH_USER_MODEL"), "foundation-migrations"),
        ("RULE_OWNER_MODEL", lambda root: migrate_after(root, "settings.RULE_OWNER_MODEL"), "foundation-migrations"),
        (
            "RULE_OWNER_MODEL",
            lambda root: migrate_after(root, 'getattr(settings, "RULE_OWNER_MODEL")'),
            "foundation-migrations",
        ),
    ],
    ids=["relation", "proxied-relation", "migration", "migration-any-setting", "migration-getattr"],
)
def test_a_setting_that_names_a_model_moved_off_its_ledgered_target_gets_a_first_run(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    setting: str,
    setup: Callable[[Path], None],
    rule: str,
) -> None:
    """The setting names a feature product's model, which the ledger records against the foundation
    product. A commit that changes only the setting makes that line stale."""
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    append(repo, LOADED_SETTINGS, f'{setting} = "catalog.CatalogEntry"\n')
    setup(repo)
    write_ledger(repo)
    commit(repo, "the setup")
    built = hook(repo, True, monkeypatch)[2]
    assert (mode(built)[0], focus(built)["error"]) == ("first-run", ""), built
    text = (repo / LOADED_SETTINGS).read_text()
    write(repo, LOADED_SETTINGS, text.replace("catalog.CatalogEntry", "posthog.User"))
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    assert (full_code, blocking(full)[0]) == (1, [("ledger-stale", "")]), full_text
    assert f"stale  {rule} " in full_text, full_text
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert (focused_code, blocking(focused)) == (full_code, blocking(full)), (full_text, focused_text)
    assert mode(focused) == ("first-run", MOVED_FACT.format("settings")), focused
    # The first run counted the line's file under the moved setting: a retry is no way past it.
    again_code, again_text, again = hook(repo, True, monkeypatch)
    assert (again_code, blocking(again)) == (full_code, blocking(full)), (full_text, again_text)
    assert mode(again)[0] == "full", again


# The commit files' own pack edges are not in a quick link: a line that only one of them counts reads
# as gone, whether or not the commit removes the edge.
@pytest.mark.parametrize("dropped", [False, True], ids=["edge-kept", "edge-dropped"])
def test_an_edit_beside_a_pack_edges_ledger_line_gets_the_full_hooks_verdict(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    dropped: bool,
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    plain = (repo / RULE_MODELS).read_text()
    relate_to(repo, '"catalog.CatalogEntry"')
    write_ledger(repo)
    commit(repo, "the setup")
    assert mode(hook(repo, True, monkeypatch)[2])[0] == "first-run"
    if dropped:
        write(repo, RULE_MODELS, plain)
    append(repo, RULE_MODELS, "# one more line\n")
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    assert full_code == (1 if dropped else 0), full_text
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert (focused_code, blocking(focused)) == (full_code, blocking(full)), (full_text, focused_text)


# The staged ledger drops the line, with the relation or without it.
@pytest.mark.parametrize("dropped", [False, True], ids=["edge-kept", "edge-dropped"])
def test_a_commit_that_drops_a_pack_edges_ledger_line_gets_the_full_hooks_verdict(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    dropped: bool,
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    plain = (repo / RULE_MODELS).read_text()
    relate_to(repo, '"catalog.CatalogEntry"')
    related = (repo / RULE_MODELS).read_text()
    write_ledger(repo)
    commit(repo, "the setup")
    assert mode(hook(repo, True, monkeypatch)[2])[0] == "first-run"
    write(repo, RULE_MODELS, plain)
    shrink_the_ledger(repo)
    if not dropped:
        write(repo, RULE_MODELS, related + "# one more line\n")
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    assert full_code == (0 if dropped else 1), full_text
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert (focused_code, blocking(focused)) == (full_code, blocking(full)), (full_text, focused_text)


RULE_LOGIC = "products/access_control/backend/logic/rules.py"
RULE_ENTRIES = "products/access_control/backend/logic/entries.py"
# A served rule that reads an edge only the pack makes, with a line per module pair.
RELATION_RULE = MIGRATION_RULE.replace("foundation-migrations", "foundation-modules").replace(
    "migration-parent", "relation"
)


def relate_to_the_catalog(root: Path) -> str:
    """HEAD's ledger records what a foundation product's model relates to, which only a pack edge
    counts, and what its logic imports. Gives the model file's text without the relation."""
    plain = (root / RULE_MODELS).read_text()
    write(root, PRICE_BADGE, CLEAN_BADGE)
    relate_to(root, '"catalog.CatalogEntry"')
    write(
        root, RULE_ENTRIES, "from products.catalog.backend.facade.api import count_entries\n\nCOUNT = count_entries\n"
    )
    write_ledger(root)
    commit(root, "the setup")
    return plain


def refresh_the_models(root: Path, text: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A pull brings `text` as the model file, and a commit to a file that imports it passes: the
    check links the model file again and writes its results into the index."""
    write(root, RULE_MODELS, text)
    commit(root, "an edit the index never saw")
    append(root, RULE_LOGIC, "# one more line\n")
    git(root, "add", "-A")
    code, text, report = hook(root, True, monkeypatch)
    assert (code, mode(report), focus(report)["refreshed"]) == (0, ("quick", ""), 1), text


def test_a_refreshed_file_keeps_its_pack_edges_ledger_line(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    append(repo, PRESET, RELATION_RULE)
    plain = relate_to_the_catalog(repo)
    assert mode(hook(repo, True, monkeypatch)[2])[0] == "first-run"
    refresh_the_models(repo, (repo / RULE_MODELS).read_text() + "# one more line\n", monkeypatch)
    # The index counts the line still, so the retry has nothing to ask the full check about.
    code, text, report = hook(repo, True, monkeypatch)
    assert (code, mode(report)) == (0, ("quick", "")), text

    # A commit that does drop the relation makes the line stale.
    commit(repo, "a commit beside the models")
    write(repo, RULE_MODELS, plain)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    assert (full_code, blocking(full)[0]) == (1, [("ledger-stale", "")]), full_text
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert (focused_code, blocking(focused)) == (full_code, blocking(full)), (full_text, focused_text)


def drop_the_other_finding_of_the_pair(root: Path) -> None:
    """The relation left with the pull, so this import is the last finding of its package pair."""
    write(root, RULE_ENTRIES, "COUNT = None\n")


def move_the_finding_to_the_logic(root: Path) -> None:
    """The pull left the relation's line in the ledger, and it pays for the same finding here."""
    append(
        root,
        RULE_LOGIC,
        "\n\ndef entries() -> object:\n    from products.catalog.backend.models import CatalogEntry\n\n    return CatalogEntry\n",
    )


# A pull drops the relation itself, and the check that refreshes its file cannot see that.
@pytest.mark.parametrize(
    ("rule", "change"),
    [
        ("", drop_the_other_finding_of_the_pair),
        (RELATION_RULE.replace('["src.module"]', '["dst.module"]'), move_the_finding_to_the_logic),
    ],
    ids=["package-line", "payer"],
)
def test_a_pack_edge_that_left_with_a_pull_gives_the_full_hooks_verdict(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    rule: str,
    change: Callable[[Path], None],
) -> None:
    append(repo, PRESET, rule)
    plain = relate_to_the_catalog(repo)
    assert mode(hook(repo, True, monkeypatch)[2])[0] == "first-run"
    refresh_the_models(repo, plain, monkeypatch)
    commit(repo, "a commit beside the models")
    change(repo)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    assert full_code == 1, full_text
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert (focused_code, blocking(focused)) == (full_code, blocking(full)), (full_text, focused_text)


# Each commit makes a ledger line stale in a file it does not stage: through an export, through a
# cycle, through a load by setting name.
STALE_AFTER_A_FIRST_RUN = pytest.mark.parametrize(
    "change",
    [export_entry_table, drop_catalog_import, move_a_loaded_setting_off_its_ledgered_target],
    ids=["new-export", "broken-cycle", "loaded-setting"],
)
STALE_OUTSIDE = check.STALE_OUTSIDE


def shrink_the_ledger(root: Path) -> None:
    shrunk = run(root, root.parent / "work-shrink", lambda c: c.shrink_ledger())
    assert shrunk.startswith("exit 0"), shrunk


@STALE_AFTER_A_FIRST_RUN
def test_a_retry_of_a_first_run_that_blocked_on_a_line_outside_the_commit_blocks_too(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[Path], None],
) -> None:
    """The first run builds the index from the staged tree, so the index counts the line's file
    under the commit's own change, and nothing in it says that HEAD had more."""
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    commit(repo, "the setup")
    change(repo)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    assert (full_code, blocking(full)[0]) == (1, [("ledger-stale", "")]), full_text
    first_code, first_text, first = hook(repo, True, monkeypatch)
    assert (first_code, blocking(first)) == (full_code, blocking(full)), (full_text, first_text)
    assert mode(first)[0] == "first-run", first
    again_code, again_text, again = hook(repo, True, monkeypatch)
    assert (again_code, blocking(again)) == (full_code, blocking(full)), (full_text, again_text)
    assert mode(again) == ("full", STALE_OUTSIDE), again
    # An edit of the blocked commit that leaves the line stale is no way past it either.
    write(repo, PRICE_BADGE, CLEAN_BADGE + "\n\nLABEL = 'badge'\n")
    git(repo, "add", "-A")
    edited_code, edited_text, edited = hook(repo, True, monkeypatch)
    assert (edited_code, blocking(edited)) == (full_code, blocking(full)), (full_text, edited_text)

    shrink_the_ledger(repo)
    git(repo, "add", "-A")
    code, text, report = hook(repo, True, monkeypatch)
    assert (code, mode(report)) == (0, ("quick", "")), text


@STALE_AFTER_A_FIRST_RUN
def test_a_retry_of_a_first_run_that_passed_stays_quick(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[Path], None],
) -> None:
    """The commit drops the lines it makes stale, so the retry has nothing to hand off. The same
    commit without the ledger's part leaves them stale, and blocks as in the full hook."""
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    commit(repo, "the setup")
    change(repo)
    shrink_the_ledger(repo)
    git(repo, "add", "-A")
    first_code, first_text, first = hook(repo, True, monkeypatch)
    assert (first_code, mode(first)[0]) == (0, "first-run"), first_text
    again_code, again_text, again = hook(repo, True, monkeypatch)
    assert (again_code, mode(again)) == (0, ("quick", "")), again_text

    git(repo, "checkout", "HEAD", "--", "hoglint.ledger")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    assert (full_code, blocking(full)[0]) == (1, [("ledger-stale", "")]), full_text
    code, text, report = hook(repo, True, monkeypatch)
    assert (code, blocking(report)) == (full_code, blocking(full)), (full_text, text)
    assert mode(report) == ("full", STALE_OUTSIDE), report


def test_a_line_head_already_had_stale_sends_only_a_retry_to_the_full_check(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ledger at HEAD records a finding the code no longer has. No commit after it caused that,
    so none blocks. While the index holds the commit's file as HEAD has it, the check stays quick;
    a retry reads the index the first check patched, which cannot tell who caused the line."""
    record_one_finding(repo, "a recorded finding")
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    commit(repo, "a ledger line the code no longer has")
    assert mode(hook(repo, True, monkeypatch)[2])[0] == "first-run"
    write(repo, "posthog/api/badge_note.py", "NOTE = 'badge'\n")
    git(repo, "add", "-A")
    full_code, full_text, _ = hook(repo, False, monkeypatch)
    code, text, report = hook(repo, True, monkeypatch)
    assert (code, full_code, mode(report)) == (0, 0, ("quick", "")), (full_text, text)
    code, text, report = hook(repo, True, monkeypatch)
    assert (code, mode(report)) == (0, ("full", STALE_OUTSIDE)), text


def edit_the_file_of_a_stale_line(root: Path) -> None:
    """HEAD's ledger records a finding of the commit's own file that its code no longer has. The
    index cannot tell that from a count it took beside another tree's code."""
    record_one_finding(root, "a recorded finding")
    write(root, PRICE_BADGE, CLEAN_BADGE)
    commit(root, "a ledger line the code no longer has")


def pull_a_recorded_finding(root: Path) -> None:
    """A file the index never saw holds a finding the ledger records: the index counts none."""
    record_one_finding(root, "a recorded finding")


UNKNOWN_AT_HEAD = "a stale ledger line whose count at HEAD the index does not know"


# Each case: what HEAD gets before and after the index is built, the file each commit edits, and
# what its check and its retry run.
@pytest.mark.parametrize(
    ("before", "after", "path", "runs"),
    [
        (edit_the_file_of_a_stale_line, nothing, PRICE_BADGE, ("full", UNKNOWN_AT_HEAD)),
        (nothing, pull_a_recorded_finding, "posthog/api/badge_note.py", ("quick", "")),
    ],
    ids=["line-of-the-commit", "line-of-a-stale-file"],
)
def test_a_line_that_looks_stale_beside_a_commit_that_did_not_cause_it_never_blocks(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    before: Callable[[Path], None],
    after: Callable[[Path], None],
    path: str,
    runs: tuple[str, str],
) -> None:
    write(repo, "posthog/api/badge_note.py", "NOTE = 'badge'\n")
    commit(repo, "the setup")
    before(repo)
    assert mode(hook(repo, True, monkeypatch)[2])[0] == "first-run"
    after(repo)
    append(repo, path, "\nLABEL = 'badge'\n")
    git(repo, "add", "-A")
    full_code, full_text, _ = hook(repo, False, monkeypatch)
    for _ in range(2):
        code, text, report = hook(repo, True, monkeypatch)
        assert (code, full_code, mode(report)) == (0, 0, runs), (full_text, text)


def drop_the_recorded_import(root: Path) -> None:
    write(
        root, SCHEMA, "from products.batch_exports.backend.sql import EXPORT_TABLE_SQL\n\nTABLES = [EXPORT_TABLE_SQL]\n"
    )


def edit_beside_the_recorded_import(root: Path) -> None:
    append(root, SCHEMA, "# one more line\n")


# The export makes the core module's line stale in the other worktree alone. Its check counts the
# module without the line: a first run, or a quick check that judges it as an offer reader. The
# export's file then differs from the index here, until a commit that reads it brings it back
# (`refreshed`); the module's count stays short either way. A quick link that still reads the other
# worktree's export finds no line in the staged code, whether or not the commit drops it.
@pytest.mark.parametrize(
    ("built", "refreshed", "change", "code", "runs"),
    [
        (False, False, drop_the_recorded_import, 1, ("full", UNKNOWN_AT_HEAD)),
        (True, False, drop_the_recorded_import, 1, ("full", UNKNOWN_AT_HEAD)),
        (True, True, drop_the_recorded_import, 1, ("full", UNKNOWN_AT_HEAD)),
        (True, False, edit_beside_the_recorded_import, 0, ("full", UNKNOWN_AT_HEAD)),
        (True, True, edit_beside_the_recorded_import, 0, ("quick", "")),
    ],
    ids=["dropped-after-a-first-run", "dropped", "dropped-export-refreshed", "kept", "kept-export-refreshed"],
)
def test_a_file_another_worktree_counted_beside_its_own_change_gets_the_full_hooks_verdict(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    built: bool,
    refreshed: bool,
    change: Callable[[Path], None],
    code: int,
    runs: tuple[str, str],
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    commit(repo, "the setup")
    if built:
        assert mode(hook(repo, True, monkeypatch)[2])[0] == "first-run"
    other = repo.parent / "other"
    git(repo, "worktree", "add", "-q", "-b", "other", str(other))
    export_entry_table(other)
    shrink_the_ledger(other)
    git(other, "add", "-A")
    other_code, other_text, report = hook(other, True, monkeypatch)
    assert (other_code, mode(report)[0]) == (0, "quick" if built else "first-run"), other_text
    if refreshed:
        write(repo, BADGE_NOTE, "from products.catalog.backend.facade.api import price\n\nPRICE = price\n")
        git(repo, "add", "-A")
        read_code, read_text, report = hook(repo, True, monkeypatch)
        assert (read_code, mode(report), focus(report)["refreshed"]) == (0, ("quick", ""), 1), read_text
        commit(repo, "a commit that reads the export")

    change(repo)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    assert full_code == code, full_text
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert (focused_code, blocking(focused)) == (full_code, blocking(full)), (full_text, focused_text)
    assert mode(focused) == runs, focused


KAFKA_CLIENT = "posthog/kafka_client/client.py"


def test_a_commit_that_brings_a_package_line_back_stays_quick(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The commit drops the only code of a package pair the ledger records, and blocks. The next
    try brings it back: the index still counts none of the pair, and the check's own count holds."""
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    commit(repo, "the setup")
    assert mode(hook(repo, True, monkeypatch)[2])[0] == "first-run"
    client = (repo / KAFKA_CLIENT).read_text()
    write(repo, KAFKA_CLIENT, "def produce(topic: str, value: bytes) -> bool:\n    return True\n")
    git(repo, "add", "-A")
    code, text, report = hook(repo, True, monkeypatch)
    assert (code, blocking(report)[0]) == (1, [("ledger-stale", "")]), text
    write(repo, KAFKA_CLIENT, client + "\n\nRETRIES = 3\n")
    git(repo, "add", "-A")
    full_code, full_text, _ = hook(repo, False, monkeypatch)
    code, text, report = hook(repo, True, monkeypatch)
    assert (code, full_code, mode(report)) == (0, 0, ("quick", "")), (full_text, text)


def test_a_quick_check_names_the_line_that_leaves_every_module_unread(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The line sits in a file the commit does not stage, so the quick link knows its place only
    from the root it links against."""
    write(repo, FIRST, HANDOFF)
    accept(repo, repo.parent / "ledger")
    assert mode(hook(repo, True, monkeypatch)[2])[0] == "first-run"
    write(repo, "posthog/api/plugin_loader.py", LOADER)
    git(repo, "add", "-A")
    full_code, full_text, _ = hook(repo, False, monkeypatch)
    code, text, report = hook(repo, True, monkeypatch)
    assert (code, full_code, mode(report)) == (2, 2, ("quick", "")), (full_text, text)
    for shown in (text, full_text):
        assert shown.count(f"{FIRST}:3: {NAMED}") == 1, shown


def test_an_index_of_a_dropped_change_is_built_again_once(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first run blocks, and the commit goes on without the change that made the line stale.
    The index still counts the line under that change: one first run settles it, and the checks
    after it are quick."""
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    commit(repo, "the setup")
    export = (repo / CATALOG_API).read_text()
    export_entry_table(repo)
    write(repo, "posthog/api/badge_note.py", "NOTE = 'badge'\n")
    git(repo, "add", "-A")
    assert hook(repo, True, monkeypatch)[0] == 1
    write(repo, CATALOG_API, export)
    git(repo, "add", "-A")
    full_code, full_text, _ = hook(repo, False, monkeypatch)
    code, text, report = hook(repo, True, monkeypatch)
    assert (code, full_code) == (0, 0), (full_text, text)
    assert mode(report) == ("first-run", STALE_OUTSIDE), report
    code, text, report = hook(repo, True, monkeypatch)
    assert (code, mode(report)) == (0, ("quick", "")), text


# The preset's `database` field, which no rule reads, commented out as the monorepo keeps it.
UNREAD_DATABASE = '# database  = { type = "string", on = "symbol", required_on = "kind == \'model\'" }'
DATABASES_RULE = (
    "\n[rules.reads-databases]\n"
    'primitive  = "edge"\n'
    'kinds      = ["import"]\n'
    "deny       = \"dst.databases == 'nowhere'\"\n"
    'identity   = "module-pair"\n'
    'growth_key = ["src.module"]\n'
)


def drop_the_symbol_hooks(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The Django pack stands in for a plugin pack that writes symbol facts and declares no
    symbol hooks."""
    monkeypatch.delattr(DjangoPack, "symbol_inputs")


def read_the_databases_fact(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A served rule reads `databases` on symbols: the Django pack writes it from the migration
    graph, which its digest does not read."""
    text = (root / PRESET).read_text()
    assert UNREAD_DATABASE in text
    text = text.replace(UNREAD_DATABASE, 'databases = { type = "string", on = "symbol" }')
    write(root, PRESET, text + DATABASES_RULE)


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        (drop_the_symbol_hooks, "a pack writes symbol facts and declares no symbol hooks (django)"),
        (
            read_the_databases_fact,
            "a served rule reads a symbol fact the pack's digest does not cover (django: databases)",
        ),
    ],
    ids=["pack-without-symbol-hooks", "fact-outside-the-digest"],
)
def test_a_symbol_fact_no_digest_covers_sends_each_commit_to_a_first_run(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    setup: Callable[[Path, pytest.MonkeyPatch], None],
    reason: str,
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    setup(repo, monkeypatch)
    commit(repo, "the setup")
    built = hook(repo, True, monkeypatch)[2]
    assert (mode(built)[0], focus(built)["error"]) == ("first-run", ""), built
    add_a_field(repo)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    build = FocusedCheck.build
    links: list[int] = []

    def counted_build(self: FocusedCheck, *args: Any) -> Any:
        links.append(1)
        return build(self, *args)

    monkeypatch.setattr(FocusedCheck, "build", counted_build)
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert (focused_code, blocking(focused)) == (full_code, blocking(full)), (full_text, focused_text)
    assert mode(focused) == ("first-run", reason), focused
    # The index tells it before the commit's files are linked, so no quick link is thrown away.
    assert not links
    # That first run read the staged tree: checked again, no file has changed since.
    again_code, again_text, again = hook(repo, True, monkeypatch)
    assert (again_code, blocking(again)) == (full_code, blocking(full)), (full_text, again_text)
    assert mode(again) == ("quick", ""), again


def plain_record_behind_a_re_export(root: Path) -> None:
    """`common.exports` re-exports a plain class; no class base goes through it yet. No fact sits
    under `common.exports`, and its file defines no class."""
    scan_common(root)
    write(root, "common/plain.py", "class Recordable:\n    pass\n")
    write(root, "common/stored.py", STORED_RECORD)
    write(root, "common/exports.py", "from common.plain import Recordable\n")


def add_a_class_under_the_re_export(root: Path) -> None:
    write(root, "common/record.py", RECORD.replace("from common import", "from common.exports import"))


def retarget_the_re_export(root: Path) -> None:
    """The re-export now names an abstract model, which makes the class a model."""
    write(root, "common/exports.py", RECORDABLE_STORED)
    append(root, "posthog/egress/client.py", RECORD_USE)


COMPAT_WIDGET = "from vendored_compat import CompatModel\n\n\nclass CompatWidget(CompatModel):\n    pass\n"
COMPAT_USE = (
    "from posthog.models.compat_widget import CompatWidget\n\n\n"
    "def send_compat(widget: CompatWidget) -> int:\n    return 0\n"
)


def add_a_class_under_a_missing_module(root: Path) -> None:
    """`vendored_compat` exists nowhere yet, so the class is no model and has no fact."""
    write(root, "posthog/models/compat_widget.py", COMPAT_WIDGET)


def add_the_missing_module(root: Path) -> None:
    """The module now binds Django's model, which makes the class a model."""
    write(root, "vendored_compat.py", "from django.db.models import Model as CompatModel\n")
    append(root, "posthog/egress/client.py", COMPAT_USE)


STUB_RECORD_USE = (
    "from posthog.models.stub_record import StubRecord\n\n\ndef send_stub(record: StubRecord) -> int:\n    return 0\n"
)


def a_module_beside_a_plain_mixin(root: Path) -> None:
    """`posthog.stubbed` binds no class; `common.mixins` holds a plain class."""
    write(root, "common/mixins.py", "class Labelled:\n    pass\n")
    write(root, "common/stored.py", STORED_RECORD)
    write(root, "posthog/stubbed.py", "LIMIT = 1\n")


def add_a_class_under_a_stub_only_base(root: Path) -> None:
    """The stub binds `Base`, which the module's own file does not, so the class index reads it
    from the stub, and its base goes into `common.mixins`."""
    write(
        root, "posthog/stubbed.pyi", "from common.mixins import Labelled\n\nLIMIT: int\n\n\nclass Base(Labelled): ...\n"
    )
    write(
        root,
        "posthog/models/stub_record.py",
        "from posthog.stubbed import Base\n\n\nclass StubRecord(Base):\n    pass\n",
    )


def retarget_the_stub_base(root: Path) -> None:
    """`Labelled` now names an abstract model, which makes the class a model."""
    write(root, "common/mixins.py", "from common.stored import StoredRecord as Labelled\n")
    append(root, "posthog/egress/client.py", STUB_RECORD_USE)


# Each case: the files of the first run, a class the quick check adds and patches in, and a later
# commit that moves what its base resolves to without touching its file.
RETARGETS = pytest.mark.parametrize(
    ("setup", "add", "retarget"),
    [
        (plain_record_behind_a_re_export, add_a_class_under_the_re_export, retarget_the_re_export),
        (nothing, add_a_class_under_a_missing_module, add_the_missing_module),
        (a_module_beside_a_plain_mixin, add_a_class_under_a_stub_only_base, retarget_the_stub_base),
    ],
    ids=["re-export", "missing-module", "stub-only-base"],
)


@RETARGETS
def test_a_base_retargeted_after_a_quick_patch_gets_a_first_run(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    setup: Callable[[Path], None],
    add: Callable[[Path], None],
    retarget: Callable[[Path], None],
) -> None:
    """A quick check adds a class whose base goes through another module, and its patch records
    that read; a later commit retargets the base there."""
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    setup(repo)
    git(repo, "add", "-A")
    built = hook(repo, True, monkeypatch)[2]
    assert (mode(built)[0], focus(built)["error"]) == ("first-run", ""), built
    add(repo)
    git(repo, "add", "-A")
    code, text, report = hook(repo, True, monkeypatch)
    assert (code, mode(report), focus(report)["patch"]) == (0, ("quick", ""), "written"), text
    git(repo, "commit", "-qm", "a plain class")
    retarget(repo)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert full_code == 1, full_text
    assert (focused_code, blocking(focused)) == (full_code, blocking(full)), (full_text, focused_text)
    assert mode(focused)[0] == "first-run", focused


def stored_lookup(report: dict[str, Any], name: str) -> Any:
    """A lookup of the index a check's report names (`lines.focus.index`, the key's short form)."""
    with FocusedIndex().connect() as db:
        query = "SELECT body FROM lookups WHERE substr(key, 1, 12)=? AND name=?"
        (body,) = db.execute(query, (focus(report)["index"], name)).fetchone()
    return decode(body)


def test_a_first_run_stores_what_the_pack_symbol_facts_read(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each file's class bases read through other modules' bindings, a failed probe of an
    earlier star import included; and a digest of each part a file holds of what the facts read:
    a model, a binding another file reads, the settings events that build `INSTALLED_APPS`."""
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    stars_before_the_name(repo)
    write(repo, "common/exports.py", "from common.plain import Recordable\n")
    write(repo, "common/plain.py", "class Recordable:\n    pass\n")
    write(
        repo, "common/exported.py", "from common.exports import Recordable\n\n\nclass Exported(Recordable):\n    pass\n"
    )
    git(repo, "add", "-A")
    built = hook(repo, True, monkeypatch)[2]
    assert (mode(built)[0], focus(built)["error"]) == ("first-run", ""), built
    reads = stored_lookup(built, "symbol_reads")["django"]
    assert {("common", "Recordable"), ("common", "<stars>"), ("common.first", "Recordable")} <= {
        tuple(pair) for pair in reads["common/record.py"]
    }
    assert ["common.exports", "Recordable"] in reads["common/exported.py"]
    inputs = stored_lookup(built, "symbol_inputs")["django"]
    assert set(inputs["common/first.py"]) == {"bindings", "module"}
    assert set(inputs["common/exports.py"]) == {"bindings", "module"}
    assert "classes" in inputs["posthog/models/project.py"]
    assert "settings" in inputs["posthog/settings/web.py"]
    assert "common/exported.py" not in inputs
    assert "posthog/egress/client.py" not in inputs


# The digest oracle's sequences: the cases above, and the retarget's two commits.
ORACLE = {
    **{name: (setup, [change]) for name, (setup, change, _) in SYMBOL_CASES.items()},
    "re-export-retargeted": (
        plain_record_behind_a_re_export,
        [add_a_class_under_the_re_export, retarget_the_re_export],
    ),
    "stub-only-base-retargeted": (
        a_module_beside_a_plain_mixin,
        [add_a_class_under_a_stub_only_base, retarget_the_stub_base],
    ),
}


@pytest.mark.parametrize(("setup", "changes"), list(ORACLE.values()), ids=list(ORACLE))
def test_a_commit_the_symbol_test_keeps_quick_moves_no_pack_symbol_fact(
    base: Path,  # noqa: F811 - the fixture
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    setup: Callable[[Path], None],
    changes: list[Callable[[Path], None]],
) -> None:
    """The digest oracle: after each commit, the pack symbol facts of the index's last first run
    equal those of a first run of the rolled tree, in a cache of its own, whenever the commit
    stayed quick. Equal digests must mean equal facts."""
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    setup(repo)
    commit(repo, "the setup")
    built = hook(repo, True, monkeypatch)[2]
    facts = stored_lookup(built, "symbol_facts")
    checked = built
    for change in changes:
        change(repo)
        git(repo, "add", "-A")
        checked = hook(repo, True, monkeypatch)[2]
        if mode(checked)[0] == "first-run":
            facts = stored_lookup(checked, "symbol_facts")
    if mode(checked)[0] != "quick":
        return
    monkeypatch.setenv("XDG_CACHE_HOME", str(base.parent / "oracle-cache"))
    rebuilt = hook(repo, True, monkeypatch)[2]
    assert mode(rebuilt) == ("first-run", "no index"), rebuilt
    assert stored_lookup(rebuilt, "symbol_facts") == facts


GENERIC_BOXES = (
    "posthog/api/boxes.py",
    'from typing import Generic, TypeVar\n\nT = TypeVar("T")\n\n\nclass Mixin:\n    pass\n\n\n'
    "class Box(Generic[T], Mixin):\n    pass\n\n\nclass Shelf(Box[int]):\n    pass\n",
)


def test_a_class_with_a_subscripted_base_stays_quick(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The extractor writes `Box[T]` as a value object, not a name, so the symbol test must read it.
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    assert hook(repo, True, monkeypatch)[0] == 0
    write(repo, *ONE_FINDING)
    write(repo, *GENERIC_BOXES)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert (focused_code, blocking(focused)) == (full_code, blocking(full)), (full_text, focused_text)
    assert mode(focused) == ("quick", ""), focused
    assert focus(focused).get("error", "") == "", focused


def test_a_hand_off_links_from_the_first_runs_root(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once the first run's tree is committed, a hand-off links the commit from that run's root,
    publishes nothing, stores no summary under the key a cold run stores, and gives the full
    hook's verdict."""
    linked: list[dict[str, Any]] = []
    envelopes: list[Envelope | None] = []
    stored: list[Envelope] = []
    partial, put = changes.partial, SummaryStore.put

    def track(active: changes.Capture, *args: Any) -> Any:
        result = partial(active, *args)
        linked.append(dict(active.work or {}))
        envelopes.append(active.envelope)
        return result

    def track_put(self: SummaryStore, key: Envelope, summary: Any) -> Any:
        stored.append(key)
        return put(self, key, summary)

    # A stored summary of the staged tree would stand in for both runs.
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    assert hook(repo, True, monkeypatch)[0] == 0
    git(repo, "commit", "-qm", "the first run's tree")
    one_finding(repo)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    monkeypatch.setattr(FocusedCheck, "moves_decide", payer_in_doubt)
    monkeypatch.setattr(changes, "partial", track)
    monkeypatch.setattr(SummaryStore, "put", track_put)
    # The oracle links the commit cold beside the partial link and compares the graphs.
    token = verifying.set(True)
    try:
        focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    finally:
        verifying.reset(token)
    assert focused_code == full_code == 1, (full_text, focused_text)
    assert blocking(focused) == blocking(full), (full_text, focused_text)
    assert mode(focused) == ("full", PAYER_IN_DOUBT), focused
    reused = [(work["full_path"], work["reused"] > 0, work["graph_differences"]) for work in linked]
    assert reused == [("candidates", True, [])]
    # A later full check or the push's compare would read a stored summary as a cold run's.
    assert envelopes[0] is not None
    assert envelopes[0] not in stored


# A new core module names a constant of the catalog past its export. The export another worktree adds
# makes that name an allowed one there, never here.
ENTRY_TABLE = "posthog/api/entry_table.py"
ENTRY_TABLE_USE = "from products.catalog.backend.sql import ENTRY_TABLE_SQL\n\nTABLE = ENTRY_TABLE_SQL\n"
OVERTAKEN = "another check moved the index"


def overtake(
    owner: Any, step: str, other: Path, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[int, tuple[str, str], str]]:
    """Runs the hook in the worktree `other` once, just before `owner`'s `step` runs for the first
    time. The list gets its exit code, its mode and what became of its patch."""
    ran: list[tuple[int, tuple[str, str], str]] = []
    read = getattr(owner, step)

    def overtaken(*args: Any) -> Any:
        with monkeypatch.context() as patch:
            patch.setattr(owner, step, read)
            code, _, report = hook(other, True, monkeypatch)
        monkeypatch.setattr(owner, step, read)
        ran.append((code, mode(report), focus(report)["patch"]))
        return read(*args)

    monkeypatch.setattr(owner, step, overtaken)
    return ran


@pytest.mark.parametrize(
    ("owner", "step", "runs"),
    [
        (FocusedCheck, "setup", ("full", OVERTAKEN)),
        (FocusedCheck, "build", ("full", OVERTAKEN)),
        (quick_link, "install_focused", ("quick", "")),
    ],
    ids=["after-the-blob-map", "before-the-link", "before-the-hand-outs"],
)
def test_a_check_that_another_worktree_overtakes_gets_the_full_hooks_verdict(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    owner: Any,
    step: str,
    runs: tuple[str, str],
) -> None:
    """Another worktree's check patches the index between two reads of this one. The export it wrote
    is not in this worktree, and the blob map this check read first does not say so."""
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    commit(repo, "the setup")
    assert mode(hook(repo, True, monkeypatch)[2])[0] == "first-run"
    # The first quick check writes the lazy parts, which the next ones read.
    append(repo, PRICE_BADGE, "# one more line\n")
    git(repo, "add", "-A")
    assert mode(hook(repo, True, monkeypatch)[2]) == ("quick", "")
    commit(repo, "a note")
    other = repo.parent / "other"
    git(repo, "worktree", "add", "-q", "-b", "other", str(other))
    export_entry_table(other)
    shrink_the_ledger(other)
    git(other, "add", "-A")
    write(repo, ENTRY_TABLE, ENTRY_TABLE_USE)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    assert full_code == 1, full_text

    ran = overtake(owner, step, other, monkeypatch)
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert ran == [(0, ("quick", ""), "written")]
    assert (focused_code, blocking(focused)) == (full_code, blocking(full)), (full_text, focused_text)
    assert mode(focused) == runs, focused


def test_a_patch_between_the_reads_of_the_two_stores_is_no_torn_index(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """This check reads the index before another worktree's patch and the change store after it.
    The two stores pair, so the check needs no first run."""
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    commit(repo, "the setup")
    assert mode(hook(repo, True, monkeypatch)[2])[0] == "first-run"
    other = repo.parent / "other"
    git(repo, "worktree", "add", "-q", "-b", "other", str(other))
    write(other, BADGE_NOTE, "NOTE = 'badge'\n")
    git(other, "add", "-A")
    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    ran = overtake(check, "root_body", other, monkeypatch)
    code, text, report = hook(repo, True, monkeypatch)
    assert ran == [(0, ("quick", ""), "written")]
    assert (code, blocking(report)) == (full_code, blocking(full)), (full_text, text)
    assert mode(report) == ("quick", ""), report


EXCEPTIONS = "hoglint.exceptions.toml"
WITH_A_REASON = 'reason = "the badge needs the price"\n'


# An exception for a finding the code does not have is stale. The staged code of the last case has it.
@pytest.mark.parametrize(
    ("reason", "source", "problem"),
    [
        ("", None, "exception-invalid"),
        (WITH_A_REASON, None, "exception-stale"),
        ("", (BADGE_NOTE, "NOTE = 'badge'\n"), "exception-invalid"),
        (WITH_A_REASON, (BADGE_NOTE, "NOTE = 'badge'\n"), "exception-stale"),
        (WITH_A_REASON, ONE_FINDING, ""),
    ],
    ids=["incomplete", "stale", "incomplete-beside-code", "stale-beside-code", "allows-a-finding"],
)
def test_a_staged_exceptions_file_gets_the_full_hooks_verdict(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
    source: tuple[str, str] | None,
    problem: str,
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    commit(repo, "the setup")
    assert mode(hook(repo, True, monkeypatch)[2])[0] == "first-run"
    write(repo, EXCEPTIONS, EXCEPTION.format(reason=reason))
    if source is not None:
        write(repo, *source)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    assert (full_code, problem in [kind for kind, _ in blocking(full)[0]]) == (int(bool(problem)), bool(problem)), (
        full_text
    )
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert (focused_code, blocking(focused)) == (full_code, blocking(full)), (full_text, focused_text)
    assert mode(focused) == ("full", "a staged policy file"), focused


# A class of two kinds is a config error. HEAD has it once a pull brought it, so an edit beside it
# did not cause it; the staged code causes it when the commit adds the class.
@pytest.mark.parametrize(("pulled", "code"), [(True, 3), (False, 2)], ids=["pulled", "staged"])
def test_a_config_error_from_code_gets_the_full_hooks_answer(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    pulled: bool,
    code: int,
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    commit(repo, "the setup")
    assert mode(hook(repo, True, monkeypatch)[2])[0] == "first-run"
    write(repo, *BOTH_KINDS)
    if pulled:
        commit(repo, "a class of two kinds the index never saw")
        append(repo, BOTH_KINDS[0], "# one more line\n")
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    assert full_code == code, full_text
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert (focused_code, focused_text, focused) == (full_code, full_text, full)


def break_table(path: Path, table: str) -> None:
    """Overwrites the root page of `table`, as a bad disk write leaves it: SQLite then calls the
    store malformed at the first read of the table."""
    db = sqlite3.connect(path)
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    (page,) = db.execute("SELECT rootpage FROM sqlite_master WHERE name=?", (table,)).fetchone()
    (size,) = db.execute("PRAGMA page_size").fetchone()
    db.close()
    with path.open("r+b") as file:
        file.seek((page - 1) * size)
        file.write(b"\xff" * size)


def blank_sections(frames: bool) -> Callable[[], None]:
    """Blanks stored sections in place, so SQLite reads them and their digests do not hold: the
    link's own frames, which only the native side reads, or every other section."""

    def blank() -> None:
        with connect(change_store()) as db, db:
            compare = "=" if frames else "!="
            db.execute(f"UPDATE objects SET body=zeroblob(length(body)) WHERE substr(body,1,4) {compare} ?", (b"HLZ4",))

    return blank


USE_THE_EXPORT = "    from products.catalog.backend.facade.api import count_entries\n\n    return count_entries\n"


def spoil(statement: str) -> Callable[[], None]:
    """Changes stored index values in place: SQLite still reads them, and they do not decode, or
    decode to what the index never writes."""

    def change() -> None:
        with closing(sqlite3.connect(FocusedIndex().path)) as db, db:
            assert db.execute(statement).rowcount > 0

    return change


@pytest.mark.parametrize(
    "damage",
    [
        lambda: break_table(change_store(), "roots"),
        lambda: break_table(change_store(), "pages"),
        lambda: break_table(change_store(), "objects"),
        blank_sections(False),
        blank_sections(True),
        lambda: break_table(FocusedIndex().path, "meta"),
        lambda: break_table(FocusedIndex().path, "files"),
        lambda: break_table(FocusedIndex().path, "counts"),
        spoil("UPDATE meta SET inputs=substr(inputs,2)"),
        spoil("UPDATE meta SET inputs=CAST(x'ff' AS TEXT)"),
        spoil("UPDATE meta SET created='soon'"),
        spoil("INSERT INTO failures SELECT key,'no room','soon' FROM meta"),
        spoil("UPDATE blobs SET body=substr(body,2)"),
        spoil("UPDATE files SET body=substr(body,2)"),
        spoil("UPDATE lookups SET body=substr(body,2)"),
        spoil("UPDATE handouts SET body=substr(body,2)"),
    ],
    ids=[
        "roots",
        "pages",
        "objects",
        "sections",
        "frames",
        "index-meta",
        "index-files",
        "index-counts",
        "inputs",
        "not-text",
        "created",
        "failure",
        "blob-map",
        "results",
        "lookups",
        "hand-outs",
    ],
)
def test_a_damaged_store_is_replaced_and_the_checks_are_quick_again(
    repo: Path,  # noqa: F811 - the fixture
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    damage: Callable[[], None],
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "own-cache"))
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    commit(repo, "the setup")
    assert mode(hook(repo, True, monkeypatch)[2])[0] == "first-run"
    # The first quick check stores the hand-outs, which the next ones read.
    append(repo, PRICE_BADGE, "# one more line\n")
    git(repo, "add", "-A")
    assert mode(hook(repo, True, monkeypatch)[2]) == ("quick", "")
    commit(repo, "a note")
    damage()
    # The import of an export makes the check read that module's hand-outs.
    write(repo, PRICE_BADGE, ONE_FINDING[1] + "\n\ndef entries() -> object:\n" + USE_THE_EXPORT)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    modes = []
    for _ in range(3):
        code, text, report = hook(repo, True, monkeypatch)
        assert (code, blocking(report)) == (full_code, blocking(full)), (full_text, text)
        modes.append(mode(report))
    assert "first-run" in [ran for ran, _ in modes[:2]], modes
    assert modes[2] == ("quick", ""), modes


def test_a_changed_count_in_the_index_hides_no_dropped_ledger_line(
    repo: Path,  # noqa: F811 - the fixture
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The commit stages the ledger alone, so only the index says that the code still has the
    finding of the line it drops."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "own-cache"))
    write(repo, *ONE_FINDING)
    write_ledger(repo)
    commit(repo, "the setup")
    assert mode(hook(repo, True, monkeypatch)[2])[0] == "first-run"
    spoil("UPDATE counts SET n=0")()
    ledger = (repo / "hoglint.ledger").read_text()
    kept = [line for line in ledger.splitlines(keepends=True) if "posthog.api.price_badge" not in line]
    assert len(kept) < len(ledger.splitlines()), ledger
    write(repo, "hoglint.ledger", "".join(kept))
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    assert (full_code, blocking(full)[0]) == (1, [("ledger-dropped", "")]), full_text
    code, text, report = hook(repo, True, monkeypatch)
    assert (code, blocking(report)) == (full_code, blocking(full)), (full_text, text)


# A rule that reads only a kind of edge core makes. The Django pack makes one of that kind too, for a
# model named through its module (`import a.b`, then `a.b.Model`), and only that edge counts here.
REFERENCE_RULE = (
    "\n[rules.core-model-uses]\n"
    'primitive     = "edge"\n'
    'kinds         = ["reference"]\n'
    "from          = \"src.tier == 'core'\"\n"
    "deny          = \"dst.symbol == 'products.catalog.backend.models.CatalogEntry'\"\n"
    'on_unresolved = "incomplete"\n'
    'identity      = "module-pair"\n'
    'growth_key    = ["src.module"]\n'
)
MODEL_USE = "posthog/api/entry_count.py"
MODEL_USE_TEXT = (
    "import products.catalog.backend.models\n\n\n"
    "def count() -> int:\n    return products.catalog.backend.models.CatalogEntry.objects.count()\n"
)


def drop_the_model_use(root: Path) -> None:
    write(root, MODEL_USE, "def count() -> int:\n    return 0\n")


def drop_its_ledger_line_beside_an_edit(root: Path) -> None:
    text = (root / "hoglint.ledger").read_text()
    kept = [line for line in text.splitlines(keepends=True) if not line.startswith("core-model-uses\t")]
    assert len(kept) < len(text.splitlines()), text
    write(root, "hoglint.ledger", "".join(kept))
    append(root, MODEL_USE, "# one more line\n")
    append(root, MODEL_USE, "# one more line\n")


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (lambda root: append(root, MODEL_USE, "# one more line\n"), 0),
        (drop_the_model_use, 1),
        (drop_its_ledger_line_beside_an_edit, 1),
    ],
    ids=["edit-beside-it", "use-dropped", "line-dropped"],
)
def test_a_ledger_line_that_a_pack_edge_of_a_core_kind_counts_gets_the_full_hooks_verdict(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[Path], None],
    code: int,
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    append(repo, PRESET, REFERENCE_RULE)
    write(repo, MODEL_USE, MODEL_USE_TEXT)
    write_ledger(repo)
    assert "core-model-uses" in (repo / "hoglint.ledger").read_text()
    commit(repo, "the setup")
    assert mode(hook(repo, True, monkeypatch)[2])[0] == "first-run"
    change(repo)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    assert full_code == code, full_text
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert (focused_code, blocking(focused)) == (full_code, blocking(full)), (full_text, focused_text)
    assert mode(focused)[0] == "full", focused


def test_an_offer_reader_that_loads_by_a_setting_gets_the_full_hooks_verdict(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A changed export makes the check judge a file outside the commit, which also loads a product
    function by a setting's name. The pack makes the edge of the load, and the ledger records it."""
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    text = (repo / SHELF_SETTINGS).read_text()
    write(repo, SHELF_SETTINGS, ENTRY_TABLE_USE + "\n" + text)
    write_ledger(repo)
    commit(repo, "the setup")
    assert mode(hook(repo, True, monkeypatch)[2])[0] == "first-run"
    export_entry_table(repo)
    shrink_the_ledger(repo)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    assert full_code == 0, full_text
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert (focused_code, blocking(focused)) == (full_code, blocking(full)), (full_text, focused_text)


# The Django pack sets `app_setup = "ready"` on an import in the body of an installed app's `ready()`.
# A quick link runs no pack, so there the attribute is absent.
DEPOT_APPS = "products/depot/backend/apps.py"
READY_IMPORT = "        from products.depot.backend import registration  # noqa: F401\n"
READY_LINE = "ready-imports\t"


def ready_rule(selectors: str, identity: str = '"module-pair"') -> str:
    return (
        "\n[rules.ready-imports]\n"
        'primitive  = "edge"\n'
        'kinds      = ["import"]\n'
        f"from       = \"src.module == 'products.depot.backend.apps' and 'function_local' in edge.context\"\n"
        f"{selectors}"
        f"identity   = {identity}\n"
        'growth_key = ["src.module"]\n'
    )


def import_in_ready(root: Path, name: str) -> None:
    text = (root / DEPOT_APPS).read_text()
    assert READY_IMPORT in text
    added = f"        from products.depot.backend.logic import {name}  # noqa: F401\n"
    write(root, DEPOT_APPS, text.replace(READY_IMPORT, READY_IMPORT + added))


COLD = "dst.module == 'products.depot.backend.logic.cold' and edge.surface == 'products.depot.backend.logic.cold'"


@pytest.mark.parametrize(
    ("rule", "code"),
    [
        (ready_rule(f"deny       = \"{COLD} and edge.app_setup != 'ready'\"\n"), 0),
        (ready_rule(f'select     = "{COLD}"\nallow      = "edge.app_setup == \'ready\'"\n'), 0),
        (ready_rule(f'deny       = "{COLD}"\n', '["src.module", "edge.app_setup"]'), 1),
    ],
    ids=["denies-the-absent", "allows-the-present", "names-it-in-the-identity"],
)
def test_a_row_that_a_pack_attribute_decides_gets_the_full_hooks_verdict(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    rule: str,
    code: int,
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    append(repo, PRESET, rule)
    commit(repo, "the setup")
    assert mode(hook(repo, True, monkeypatch)[2])[0] == "first-run"
    import_in_ready(repo, "cold")
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    assert full_code == code, full_text
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert (focused_code, blocking(focused)) == (full_code, blocking(full)), (full_text, focused_text)
    assert mode(focused)[0] == "full", focused


def edit_the_apps(root: Path) -> None:
    append(root, DEPOT_APPS, "# one more line\n")


def drop_the_ready_line(root: Path) -> None:
    text = (root / "hoglint.ledger").read_text()
    write(root, "hoglint.ledger", "".join(line for line in text.splitlines(True) if not line.startswith(READY_LINE)))


def drop_the_ready_line_beside_an_edit(root: Path) -> None:
    drop_the_ready_line(root)
    edit_the_apps(root)


@pytest.mark.parametrize(
    ("change", "code"),
    [(edit_the_apps, 0), (drop_the_ready_line_beside_an_edit, 1)],
    ids=["edit-beside-it", "line-dropped"],
)
def test_a_ledger_line_that_a_pack_attribute_counts_gets_the_full_hooks_verdict(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[Path], None],
    code: int,
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    append(repo, PRESET, ready_rule("deny       = \"edge.app_setup == 'ready'\"\n"))
    write_ledger(repo)
    assert READY_LINE in (repo / "hoglint.ledger").read_text()
    commit(repo, "the setup")
    assert mode(hook(repo, True, monkeypatch)[2])[0] == "first-run"
    change(repo)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    assert full_code == code, full_text
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert (focused_code, blocking(focused)) == (full_code, blocking(full)), (full_text, focused_text)
    assert mode(focused)[0] == "full", focused


def move_the_import_into_ready(root: Path) -> None:
    text = (root / DEPOT_APPS).read_text()
    local = "    from products.depot.backend.logic.transfer import move_bins\n\n    move_bins(kind)\n"
    assert local in text
    write(root, DEPOT_APPS, text.replace(local, "    return None\n"))
    import_in_ready(root, "transfer")


# A check of another file links the pulled file again and writes its counts, made without the attribute:
# too low for the first rule, too high for the second. The next commit drops the line in the ledger alone.
@pytest.mark.parametrize(
    ("rule", "pull", "code"),
    [
        ("deny       = \"edge.app_setup == 'ready'\"\n", edit_the_apps, 1),
        (
            "select     = \"dst.module == 'products.depot.backend.logic.transfer'\"\n"
            "allow      = \"edge.app_setup == 'ready'\"\n",
            move_the_import_into_ready,
            0,
        ),
    ],
    ids=["line-kept", "line-gone"],
)
def test_a_refreshed_files_pack_attribute_line_gets_the_full_hooks_verdict(
    repo: Path,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    rule: str,
    pull: Callable[[Path], None],
    code: int,
) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    append(repo, PRESET, ready_rule(rule))
    write_ledger(repo)
    commit(repo, "the setup")
    assert mode(hook(repo, True, monkeypatch)[2])[0] == "first-run"
    pull(repo)
    commit(repo, "an edit the index never saw")
    write(
        repo,
        "products/depot/backend/note.py",
        "from products.depot.backend.apps import DepotConfig\n\nAPP = DepotConfig\n",
    )
    git(repo, "add", "-A")
    found, text, report = hook(repo, True, monkeypatch)
    assert (found, mode(report), focus(report)["refreshed"]) == (0, ("quick", ""), 1), text
    commit(repo, "a commit beside the app")
    drop_the_ready_line(repo)
    git(repo, "add", "-A")
    full_code, full_text, full = hook(repo, False, monkeypatch)
    assert full_code == code, full_text
    focused_code, focused_text, focused = hook(repo, True, monkeypatch)
    assert (focused_code, blocking(focused)) == (full_code, blocking(full)), (full_text, focused_text)
