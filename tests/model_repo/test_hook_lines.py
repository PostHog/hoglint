"""`check --index --lines` on the model repository, in real git repos: a finding blocks only when
one of its places sits on a line the commit stages, a stale ledger line only when the commit
causes it, a config error only when the commit stages the config or its staged code causes the
error. Everything else is counted in one line, and the debt on the changed lines is listed
without blocking."""

from __future__ import annotations

import io
import json
import shutil
import contextlib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from hoglint import cli
from hoglint.cli import Baselines, main
from hoglint.ledger.listing import WorktreeStatus
from native.require import native_module

from model_repo.harness import copy_tree, stub_site
from model_repo.test_hook_output import EXCEPTION, FAILING_CLAIMS, LOADER, ONE_FINDING, SHELF_COUNTS, git, run, write

PRICE_BADGE = ONE_FINDING[0]
SHELF_FIX = "def shelves_in_report(team_id: int) -> int:\n    return 0\n"
INVENTORY_API = "products/inventory/backend/facade/api.py"
BAD_IMPORT = "from products.catalog.backend.logic.pricing import price_for\n"
CLEAN_BADGE = "def badge(entry_id: int) -> str:\n    return f'{entry_id} items'\n"
BLOCKED = "hoglint: this commit is blocked: "
CLEAN = "hoglint: no new problems on your staged lines."
OUTSIDE = "outside your staged lines will fail CI; run `hoglint check --index` to see"
MAY_HAVE_CAUSED = "outside your staged lines will fail CI. This commit may have caused"
NUDGE = "Existing ledger debt on a line you changed."
PAGE = "What the hook checks and what to do: hoglint help hook."
# A facade module with 23 accepted findings, each on its own line.
CATALOG_API = "products/catalog/backend/facade/api.py"
CATALOG_DEBT_LINES = (7, 12, 14, 44, 48, 52, 76, 100, 104, 108, 112, 124, 132, 136, 140, 156, 160, 164, 168)


@pytest.fixture(scope="module")
def base(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    native_module()
    root = tmp_path_factory.mktemp("hook-lines")
    repo = root / "base"
    with pytest.MonkeyPatch.context() as patch, stub_site():
        patch.setenv("XDG_CACHE_HOME", str(root / "cache"))
        copy_tree(repo)
        for product in FAILING_CLAIMS:
            (repo / "products" / product / "turbo.json").unlink()
        write(repo, "hoglint.exceptions.toml", "schema = 1\n")
        assert run(repo, root / "work", lambda c: c.check(False, True, False, True)).startswith("exit 0")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "base")
        # A check of HEAD's own tree stores HEAD's summary, as the hook of the commit before does,
        # so a line-scope run finds its baseline in the store.
        assert run(repo, root / "work", lambda c: c.check(True, False, False)).startswith("exit 0")
        yield repo


@pytest.fixture(autouse=True)
def full_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests judge the full hook. With the answer stores off, `check --index --lines` runs
    the full check (hoglint/focused/check.py), never the quick check against an index."""
    monkeypatch.setenv("HOGLINT_NO_ANSWER_CACHE", "1")


@pytest.fixture
def repo(base: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A copy of the base repo, with the module's cache and the stub site-packages. The patches go
    through the test's own `monkeypatch`: with a second patcher, a test that patches `which` again
    would put this fixture's stand-in back after this fixture's undo, for every later test of the
    process."""
    copy = tmp_path / "repo"
    shutil.copytree(base, copy, symlinks=True)
    monkeypatch.setenv("XDG_CACHE_HOME", str(base.parent / "cache"))
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/hoglint")
    with stub_site():
        yield copy


def hook(repo: Path, *flags: str) -> tuple[int, str]:
    """`hoglint check --index --lines` as the hook runs it: its exit code, stdout and stderr."""
    WorktreeStatus.taken.pop(repo.resolve(), None)
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(["--repo", str(repo), "check", "--index", "--lines", *flags])
    return code, out.getvalue() + err.getvalue()


def counting_evaluations(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each run of HEAD's tree that a baseline makes, by the tree, from now on."""
    trees: list[str] = []
    evaluate = Baselines.evaluate

    def counted(self: Baselines, policy_root: Path, ledger_path: str, head_tree: str, *args: Any, **kwargs: Any) -> Any:
        trees.append(head_tree)
        return evaluate(self, policy_root, ledger_path, head_tree, *args, **kwargs)

    monkeypatch.setattr(Baselines, "evaluate", counted)
    return trees


def commit(repo: Path, message: str) -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)


def edit(repo: Path, path: str, old: str, new: str) -> None:
    text = (repo / path).read_text()
    assert old in text, path
    (repo / path).write_text(text.replace(old, new, 1))


def touch_lines(repo: Path, path: str, numbers: tuple[int, ...]) -> None:
    """Edits each line with a comment at its end, so the line changes and its code does not."""
    lines = (repo / path).read_text().split("\n")
    for number in numbers:
        lines[number - 1] += "  # touched"
    (repo / path).write_text("\n".join(lines))


@pytest.mark.parametrize(
    "change",
    [
        lambda repo: touch_lines(repo, CATALOG_API, CATALOG_DEBT_LINES),
        lambda repo: write(repo, SHELF_COUNTS, "def shelves_in_report(team_id: int) -> int:\n    return 0\n"),
        lambda repo: git(repo, "mv", SHELF_COUNTS, "products/reports/backend/logic/shelf_totals.py"),
    ],
    ids=["debt", "stale", "rename"],
)
def test_a_stored_summary_prints_what_the_run_printed(repo: Path, change: Callable[[Path], None]) -> None:
    change(repo)
    git(repo, "add", "-A")
    assert hook(repo) == hook(repo)


def test_a_finding_on_a_staged_line_blocks(repo: Path) -> None:
    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    code, text = hook(repo)
    assert code == 1, text
    assert text.startswith(BLOCKED), text
    assert "core-internals: posthog.api.price_badge names products.catalog.backend.logic.pricing.price_for" in text
    assert "  see: hoglint explain core-internals" in text
    assert OUTSIDE not in text


def test_a_finding_only_in_the_working_tree_does_not_block(repo: Path) -> None:
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    git(repo, "add", "-A")
    write(repo, *ONE_FINDING)
    code, text = hook(repo)
    assert (code, text.splitlines()[0]) == (0, CLEAN), text


def test_a_partly_staged_file_is_judged_as_the_index_holds_it(repo: Path) -> None:
    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    write(repo, PRICE_BADGE, CLEAN_BADGE)
    code, text = hook(repo)
    assert code == 1, text
    assert "posthog.api.price_badge names products.catalog.backend.logic.pricing.price_for" in text


def test_a_finding_off_the_staged_lines_of_a_touched_file_is_counted(repo: Path) -> None:
    # An earlier commit on the branch let the finding in; this one edits another line of its file.
    write(repo, *ONE_FINDING)
    commit(repo, "a finding that CI will judge")
    edit(repo, PRICE_BADGE, "items", "entries")
    git(repo, "add", "-A")
    code, text = hook(repo)
    assert code == 0, text
    assert text.splitlines()[0] == CLEAN
    assert f"1 finding {OUTSIDE} it." in text.splitlines()
    assert "core-internals:" not in text


def test_a_finding_blocks_when_any_of_its_places_is_staged(repo: Path) -> None:
    # The contracts module's import of the enums module stays; the enums module now imports Django.
    # The finding is shown at the contracts import, which this commit does not change.
    edit(
        repo,
        "products/inventory/backend/facade/enums.py",
        "from enum import StrEnum\n",
        "from enum import StrEnum\n\nfrom django.db import models\n",
    )
    git(repo, "add", "-A")
    code, text = hook(repo)
    assert code == 1, text
    assert "contracts-no-django: products.inventory.backend.facade.contracts reaches django.db" in text
    assert "  at products/inventory/backend/facade/contracts.py:4" in text
    assert OUTSIDE not in text


@pytest.mark.parametrize(
    ("change", "expected_code", "expected_text"),
    [
        (lambda repo: write(repo, "posthog/api/plugin_loader.py", LOADER), 2, "posthog/api/plugin_loader.py:"),
        (lambda repo: write(repo, "posthog/temporal/alerts/checks_more.py", ""), 1, "temporal-placement: "),
        (
            lambda repo: git(repo, "rm", "-q", SHELF_COUNTS),
            1,
            "hoglint.ledger records 1 finding that the code no longer has.",
        ),
        (lambda repo: edit(repo, "hoglint.toml", "[discovery]", "[bogus]\n\n[discovery]"), 2, "bogus"),
        (lambda repo: git(repo, "rm", "-q", "tools/hoglint/presets/posthog.toml"), 2, ""),
    ],
    ids=[
        "unknown-on-a-staged-line",
        "new-file-finding-with-no-line",
        "deleted-file-with-debt",
        "staged-config-error",
        "deleted-preset",
    ],
)
def test_what_the_commit_stages_stops_it(
    repo: Path, change: Callable[[Path], None], expected_code: int, expected_text: str
) -> None:
    change(repo)
    git(repo, "add", "-A")
    code, text = hook(repo)
    assert code == expected_code, text
    assert expected_text in text


def test_a_staged_file_hoglint_cannot_read_stops_the_commit(repo: Path) -> None:
    (repo / "posthog/api/dangling.py").symlink_to("missing.py")
    git(repo, "add", "-A")
    code, text = hook(repo)
    assert code == 2, text
    assert text.startswith(f"{BLOCKED}1 problem.\n"), text
    assert "posthog/api/dangling.py" in text
    assert "a link that leads nowhere" in text
    assert "The fault is in hoglint" not in text
    assert "valid Python" not in text


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (lambda repo: edit(repo, "hoglint.toml", "[discovery]", "[bogus]\n\n[discovery]"), "bogus"),
        (
            lambda repo: write(repo, "hoglint.toml", (repo / "hoglint.toml").read_text() + "\n[[[not toml\n"),
            "cannot read",
        ),
    ],
    ids=["unknown-section", "not-toml"],
)
def test_a_staged_config_error_is_framed_like_every_block(
    repo: Path, change: Callable[[Path], None], error: str
) -> None:
    change(repo)
    git(repo, "add", "-A")
    code, text = hook(repo)
    assert code == 2, text
    lines = text.splitlines()
    assert lines[0] == f"{BLOCKED}the config has an error in a file that this commit stages.", text
    assert error in text
    assert "  needs a person: If you did not change the file, stop and tell the person." in lines
    assert lines[-1] == PAGE


def test_a_staged_error_behind_a_linked_config_stops_the_commit(repo: Path) -> None:
    target = "tools/hoglint/main.toml"
    (repo / "hoglint.toml").rename(repo / target)
    (repo / "hoglint.toml").symlink_to(target)
    commit(repo, "a linked config")
    write(repo, target, (repo / target).read_text() + "\n[[[not toml\n")
    git(repo, "add", "-A")
    code, text = hook(repo)
    assert code == 2, text


def test_a_break_on_lines_the_commit_does_not_change_is_counted(repo: Path) -> None:
    # The contracts module's import of the enums module, an unchanged line, no longer resolves.
    git(repo, "rm", "-q", "products/inventory/backend/facade/enums.py")
    code, text = hook(repo)
    assert code == 0, text
    assert text.splitlines()[0] == CLEAN
    assert f" {MAY_HAVE_CAUSED} them: " in text.splitlines()[-1], text


def test_a_finding_the_commit_causes_off_its_lines_says_the_commit_may_have_caused_it(repo: Path) -> None:
    # The facade stops handing the name out, and a core caller that this commit does not touch now
    # reaches past it.
    edit(repo, INVENTORY_API, "import restock_threshold as restock_threshold\n", "import restock_threshold\n")
    git(repo, "add", "-A")
    code, text = hook(repo)
    assert code == 0, text
    assert text.splitlines()[0] == CLEAN
    assert text.splitlines()[-1].startswith(f"1 finding {MAY_HAVE_CAUSED} it"), text


def test_new_ledger_lines_block(repo: Path) -> None:
    write(repo, *ONE_FINDING)
    assert run(repo, repo.parent / "work-record", lambda c: c.check(False, True, False, True)).startswith("exit 0")
    git(repo, "add", "-A")
    code, text = hook(repo)
    assert code == 1, text
    assert text.startswith(f"{BLOCKED}1 problem.\n"), text
    assert "This change adds 1 line to hoglint.ledger, with no policy change." in text
    assert NUDGE not in text
    assert "Debt that this commit records in hoglint.ledger, on a line you changed." in text
    assert "  posthog/api/price_badge.py:1: core-internals " in text


@pytest.mark.parametrize(("staged", "expected"), [(True, 1), (False, 0)])
def test_a_problem_in_the_exceptions_file_blocks_when_the_commit_stages_it(
    repo: Path, staged: bool, expected: int
) -> None:
    write(repo, *ONE_FINDING)
    write(repo, "hoglint.exceptions.toml", EXCEPTION.format(reason=""))
    if not staged:
        commit(repo, "an exception without a reason")
        write(repo, "products/inventory/backend/logic/totals.py", CLEAN_BADGE)
    git(repo, "add", "-A")
    code, text = hook(repo)
    assert code == expected, text
    assert ("needs a person: a person writes and reviews exceptions." in text) == staged


@pytest.mark.parametrize("added", [True, False], ids=["added-by-the-commit", "already-at-head"])
def test_an_exception_the_commit_adds_for_a_finding_gets_a_line_that_does_not_block(repo: Path, added: bool) -> None:
    write(repo, *ONE_FINDING)
    write(repo, "hoglint.exceptions.toml", EXCEPTION.format(reason='reason = "the badge needs the price"\n'))
    if not added:
        # HEAD holds the exception; the commit stages the file with another reason, which changes
        # nothing the exception allows.
        commit(repo, "a finding and its exception")
        edit(repo, "hoglint.exceptions.toml", "the badge needs the price", "the facade has no price yet")
    git(repo, "add", "-A")
    code, text = hook(repo)
    assert (code, text.splitlines()[0]) == (0, CLEAN), text
    notice = (
        "This commit adds 1 exception in hoglint.exceptions.toml: exception #0 (core-internals) allows 1 finding. "
        "It does not block: its owners review it in CI. "
        "An agent must not add exceptions to silence a finding; tell the person instead."
    )
    assert (notice in text.splitlines()) == added, text


SCOPED_EXCEPTION = """
[[exception]]
rule  = "core-internals"
match = {{ "dst.symbol" = "products.catalog.backend.logic.pricing.price_for" }}
reason = "the {scope} code needs the price until the facade has it"
owners = ["team-devex"]
scope = "{scope}"
review_by = 2027-03-01
"""
PRICE_TEST = (
    "posthog/test/test_price_badge.py",
    "from products.catalog.backend.logic.pricing import price_for\n\n\n"
    "def test_price() -> None:\n    assert price_for(1)\n",
)


def test_an_added_exception_counts_only_the_findings_in_its_scope(repo: Path) -> None:
    # HEAD's prod exception allows the prod finding; the commit adds a test exception with the
    # same match and a test that makes a finding only the test exception allows.
    write(repo, *ONE_FINDING)
    write(repo, "hoglint.exceptions.toml", "schema = 1\n" + SCOPED_EXCEPTION.format(scope="prod"))
    commit(repo, "a prod finding and its exception")
    write(repo, *PRICE_TEST)
    write(
        repo,
        "hoglint.exceptions.toml",
        "schema = 1\n" + SCOPED_EXCEPTION.format(scope="prod") + SCOPED_EXCEPTION.format(scope="test"),
    )
    git(repo, "add", "-A")
    code, text = hook(repo)
    assert (code, text.splitlines()[0]) == (0, CLEAN), text
    assert "exception #1 (core-internals) allows 1 finding." in text, text


def test_debt_in_a_renamed_file_does_not_block(repo: Path) -> None:
    git(repo, "mv", SHELF_COUNTS, "products/reports/backend/logic/shelf_totals.py")
    code, text = hook(repo)
    assert code == 0, text
    assert text.splitlines()[0] == CLEAN
    moved = (
        "2 problems outside your staged lines will fail CI: findings moved, and hoglint.ledger records their old "
        "place. Run `hoglint check --write-ledger`, then stage hoglint.ledger."
    )
    assert moved in text.splitlines(), text
    assert NUDGE not in text


def test_a_fix_that_leaves_a_stale_ledger_line_blocks_until_the_ledger_shrinks(repo: Path) -> None:
    write(repo, SHELF_COUNTS, "def shelves_in_report(team_id: int) -> int:\n    return 0\n")
    git(repo, "add", "-A")
    code, text = hook(repo)
    assert code == 1, text
    assert text.startswith(f"{BLOCKED}1 problem.\n"), text
    assert "Do not hand-edit hoglint.ledger, hoglint.exceptions.toml" in text
    assert "hoglint.ledger records 1 finding that the code no longer has." in text
    assert "run `hoglint ledger shrink`, then stage hoglint.ledger" in text
    shrunk = run(repo, repo.parent / "work-shrink", lambda c: c.shrink_ledger())
    assert shrunk.startswith("exit 0\nremoved or lowered 1 line of hoglint.ledger\n"), shrunk
    git(repo, "add", "--", "hoglint.ledger")
    code, text = hook(repo)
    assert (code, text.splitlines()[0]) == (0, CLEAN), text


def test_a_staged_ledger_shrink_for_debt_the_staged_code_still_has_blocks(repo: Path) -> None:
    # `ledger shrink` reads the working tree: the fix stays unstaged, the shrunk ledger is staged.
    write(repo, SHELF_COUNTS, SHELF_FIX)
    assert run(repo, repo.parent / "work-shrink", lambda c: c.shrink_ledger()).startswith("exit 0")
    git(repo, "add", "--", "hoglint.ledger")
    code, text = hook(repo)
    assert code == 1, text
    assert text.startswith(f"{BLOCKED}1 problem.\n"), text
    title = "The staged hoglint.ledger removes or lowers 1 line of 1 finding that the staged code still has."
    assert title in text.splitlines(), text
    assert "`hoglint ledger shrink` reads the working tree, not the index" in text
    assert "git restore --staged hoglint.ledger" in text
    assert OUTSIDE not in text
    git(repo, "add", "--", SHELF_COUNTS)
    code, text = hook(repo)
    assert (code, text.splitlines()[0]) == (0, CLEAN), text


def test_a_stale_line_an_earlier_commit_left_is_counted(repo: Path) -> None:
    write(repo, SHELF_COUNTS, "def shelves_in_report(team_id: int) -> int:\n    return 0\n")
    commit(repo, "a fix without the ledger")
    write(
        repo,
        "products/inventory/backend/logic/totals.py",
        "def total(items: list[int]) -> int:\n    return sum(items)\n",
    )
    git(repo, "add", "-A")
    code, text = hook(repo)
    assert code == 0, text
    assert f"1 problem {OUTSIDE} it." in text.splitlines()


def test_a_config_error_the_commit_does_not_stage_lets_it_continue(repo: Path) -> None:
    edit(repo, "hoglint.toml", "[discovery]", "[bogus]\n\n[discovery]")
    commit(repo, "a broken config")
    write(
        repo,
        "products/inventory/backend/logic/totals.py",
        "def total(items: list[int]) -> int:\n    return sum(items)\n",
    )
    git(repo, "add", "-A")
    code, text = hook(repo)
    assert code == 3, text
    assert "bogus" in text
    assert "The commit continues. CI runs the full check." in text


# A class that matches two kinds is a config error that the code, not the config, causes.
BOTH_KINDS = (
    "products/inventory/backend/logic/both.py",
    "from django.db import models\n\n\nclass Both(models.Manager, models.QuerySet):\n    pass\n",
)
BOTH_ERROR = "products.inventory.backend.logic.both.Both: matches kinds manager, queryset"


def test_staged_code_that_gives_the_config_an_error_blocks(repo: Path) -> None:
    write(repo, *BOTH_KINDS)
    git(repo, "add", "-A")
    code, text = hook(repo)
    assert code == 2, text
    lines = text.splitlines()
    assert lines[0] == f"{BLOCKED}the staged code gives the config an error that HEAD does not have.", text
    assert f"  {BOTH_ERROR}" in lines
    assert lines[-1] == PAGE


def test_a_config_error_from_code_head_has_too_lets_the_commit_continue(repo: Path) -> None:
    write(repo, *BOTH_KINDS)
    commit(repo, "a class of two kinds")
    write(
        repo,
        "products/inventory/backend/logic/totals.py",
        "def total(items: list[int]) -> int:\n    return sum(items)\n",
    )
    git(repo, "add", "-A")
    head_tree = cli.git(repo, "rev-parse", "HEAD^{tree}").strip()
    head_runs: list[str] = []
    real_run = cli.Runner.run

    def counted_run(self: cli.Runner, *args: Any, **kwargs: Any) -> cli.Run:
        if kwargs.get("tree") == head_tree:
            head_runs.append(head_tree)
        return real_run(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cli.Runner, "run", counted_run)
        code, text = hook(repo)
    assert code == 3, text
    assert BOTH_ERROR in text
    assert "The commit continues. CI runs the full check." in text
    # The baseline's run of HEAD gave the error; the error path reuses it, with no second run.
    assert len(head_runs) == 1, head_runs


def test_an_advisory_row_on_a_staged_line_gets_one_line(repo: Path) -> None:
    edit(
        repo,
        "products/reports/backend/health_checks.py",
        "from posthog.dags.backfill import backfill_partition\n",
        "from posthog.dags.backfill import backfill_partition\nfrom posthog.dags import backfill\n",
    )
    git(repo, "add", "-A")
    code, text = hook(repo)
    assert code == 0, text
    advisory = [line for line in text.splitlines() if line.startswith("hoglint (advisory, does not block) ")]
    assert len(advisory) == 1, text
    assert advisory[0].startswith(
        "hoglint (advisory, does not block) health-checks-no-dags at products/reports/backend/health_checks.py:"
    )
    assert advisory[0].endswith("CI records it. `hoglint explain health-checks-no-dags` says what it reports.")


def test_debt_on_changed_lines_is_listed_capped_and_never_blocks(repo: Path) -> None:
    touch_lines(repo, CATALOG_API, CATALOG_DEBT_LINES)
    git(repo, "add", "-A")
    code, text = hook(repo)
    assert code == 0, text
    lines = text.splitlines()
    assert lines[0] == CLEAN
    at = lines.index(next(line for line in lines if line.startswith(NUDGE)))
    rows = [line for line in lines[at + 1 :] if line.startswith(f"  {CATALOG_API}:")]
    assert len(rows) == 10, text
    assert lines[at + 11] == "  and 13 more: `hoglint check --index --lines --json` lists every row under `lines.debt`."
    assert "hoglint ledger shrink" in lines[at]
    assert "Never add ledger lines or exceptions to silence this." in lines[at]
    assert all("hoglint explain " in row for row in rows)


def test_hints_name_the_command_that_ran_when_hoglint_is_not_on_path(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    venv = repo / ".venv-bin" / "hoglint"
    venv.parent.mkdir()
    venv.write_text("")
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(cli.sys, "argv", [str(venv), "check", "--index", "--lines"])
    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    code, text = hook(repo)
    assert code == 1, text
    assert f"  see: {venv} explain core-internals" in text


@pytest.mark.parametrize("flags", [("--write-ledger",), ("--changed",), ("--all",), ("--rule", "x")])
def test_lines_takes_no_other_mode(repo: Path, flags: tuple[str, ...]) -> None:
    with pytest.raises(SystemExit) as raised:
        hook(repo, *flags)
    assert raised.value.code == 2


# ── HEAD's summary on a store miss ──

TOTALS = "products/inventory/backend/logic/totals.py"


def lines_json(repo: Path) -> dict[str, Any]:
    _, text = hook(repo, "--json")
    return json.loads(text)["lines"]


def new_head(repo: Path, name: str) -> None:
    """A commit whose tree no other test makes, as after a pull: the module's store, which every
    test shares, has no summary of it."""
    write(repo, TOTALS, f"def total(items: list[int]) -> int:\n    return 0  # {name}\n")
    commit(repo, f"a new HEAD for {name}")


def test_a_store_miss_with_nothing_staged_that_needs_head_does_not_run_heads_tree(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new_head(repo, "nothing-needs-head")
    edit(repo, TOTALS, "return 0", "return len(items)")
    git(repo, "add", "-A")
    evaluations = counting_evaluations(monkeypatch)
    skipped = hook(repo)
    assert (skipped[0], skipped[1].splitlines()[0]) == (0, CLEAN), skipped[1]
    data = lines_json(repo)
    assert evaluations == []
    assert data["head_skipped"] is True
    assert data["outside"]["unattributed_unknowns"] > 0
    # `check --index` computes HEAD's summary and stores it; the line scope then reads it, and
    # prints what it printed without it.
    assert main(["--repo", str(repo), "check", "--index"]) == 0
    assert len(evaluations) == 1
    assert hook(repo) == skipped
    data = lines_json(repo)
    assert (data["head_skipped"], data["outside"]["unattributed_unknowns"]) == (False, 0)
    assert len(evaluations) == 1


def test_a_store_miss_says_less_off_the_staged_lines_and_judges_the_same(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The change of `test_a_finding_the_commit_causes_off_its_lines_says_the_commit_may_have_caused_it`
    # on a new HEAD: without HEAD's summary the line counts the finding, and does not say the
    # commit may have caused it. CI judges it.
    new_head(repo, "says-less")
    edit(repo, INVENTORY_API, "import restock_threshold as restock_threshold\n", "import restock_threshold\n")
    git(repo, "add", "-A")
    evaluations = counting_evaluations(monkeypatch)
    code, text = hook(repo)
    assert evaluations == []
    assert (code, text.splitlines()[0]) == (0, CLEAN), text
    assert text.splitlines()[-1] == f"1 finding {OUTSIDE} it.", text
    assert lines_json(repo)["head_skipped"] is True
    assert evaluations == []


@pytest.mark.parametrize(
    ("change", "expected_code", "expected_text"),
    [
        (lambda repo: write(repo, "posthog/api/plugin_loader.py", LOADER), 2, "posthog/api/plugin_loader.py:"),
        (
            lambda repo: git(repo, "rm", "-q", SHELF_COUNTS),
            1,
            "hoglint.ledger records 1 finding that the code no longer has.",
        ),
    ],
    ids=["unknown-on-a-staged-line", "stale-ledger-line"],
)
def test_a_store_miss_runs_heads_tree_when_what_the_commit_owns_needs_it(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[Path], None],
    expected_code: int,
    expected_text: str,
) -> None:
    new_head(repo, f"needs-head-{expected_code}")
    change(repo)
    git(repo, "add", "-A")
    evaluations = counting_evaluations(monkeypatch)
    code, text = hook(repo)
    assert len(evaluations) == 1
    assert code == expected_code, text
    assert expected_text in text
    assert lines_json(repo)["head_skipped"] is False
    assert len(evaluations) == 1
