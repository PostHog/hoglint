"""The locks of 0.3.0 as rules and ledger records, through `compare` and the hook, on a small git
repo (tests/native/test_offers.py's config): `facade-bypass` (lock A) and `core-internals` (lock D)
block with a ledger; `public-surface` keeps removal records and clean packages (locks C and B,
hoglint/ledger/removals.py). Each case of an attacker's bypass of Dec 1 is named by its id."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hoglint.ledger.scan import ProtocolError, ScanSummary
from native.test_offers import CONFIG, FILES

from rules.test_compare import git_in, hoglint, needs_extractor, write_files

LOGIC = "products.billing.logic"
RECORD = f"removed:public-surface\talerts\t{LOGIC}.secret\t1"


def committed(tmp_path: Path, files: dict[str, str]) -> Path:
    """A repo whose one commit, on branch `base`, holds `files` and the ledger of their debt."""
    repo = tmp_path / "repo"
    write_files(repo, files)
    git_in(repo, "init", "-q")
    written = hoglint(repo, "check", "--write-ledger", "--record-growth")
    assert written.returncode in (0, 1), written.stdout + written.stderr
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    git_in(repo, "branch", "base")
    return repo


def change(repo: Path, files: dict[str, str | None]) -> None:
    """Writes or, for None, deletes each file, and stages the change."""
    for path, text in files.items():
        if text is None:
            git_in(repo, "rm", "-q", path)
        else:
            write_files(repo, {path: text})
    git_in(repo, "add", "-A")


def compare(repo: Path, base: str = "base") -> tuple[int, str]:
    found = hoglint(repo, "compare", "--base", base, "--all")
    return found.returncode, found.stdout + found.stderr


def grew(out: str, rule: str) -> bool:
    """Whether compare's code growth names `rule`."""
    section = out.split("code growth (fails)", 1)
    return len(section) == 2 and f"  {rule} " in section[1].split("\n\n", 1)[0].split("admitted moves")[0]


# ── facade-bypass: a new use may not go around an export of the same object (lock A) ──


@needs_extractor
def test_a_new_bypass_of_an_exact_export_blocks_and_names_the_export(tmp_path: Path) -> None:
    repo = committed(tmp_path, FILES)
    change(repo, {"products/alerts/more.py": f"from {LOGIC} import charge\n"})
    code, out = compare(repo)
    assert code == 1, out
    assert grew(out, "facade-bypass"), out
    hook = hoglint(repo, "check", "--index")
    assert hook.returncode == 1, hook.stdout
    assert "products.billing.facade.charge hands it out to it" in hook.stdout


@needs_extractor
def test_a_module_import_used_for_an_exported_function_blocks(tmp_path: Path) -> None:
    # Codex hole 1 (Dec 1): `from products.billing import logic` and `logic.charge()`.
    repo = committed(tmp_path, FILES)
    change(
        repo,
        {"products/alerts/more.py": "from products.billing import logic\n\n\ndef go():\n    return logic.charge()\n"},
    )
    code, out = compare(repo)
    assert code == 1, out
    assert grew(out, "facade-bypass"), out


@needs_extractor
@pytest.mark.parametrize(
    ("relay", "path"),
    [
        # A2: another product's facade re-exports the object.
        pytest.param("products/crm/facade.py", "products.crm.facade", id="A2 another facade"),
        # The core re-export limit of D129, closed for an object an export offers.
        pytest.param("core/models.py", "core.models", id="core re-export"),
        # A4: a module the rules leave out as history relays the object; judged at the origin, the
        # relay hides nothing.
        pytest.param("products/alerts/migrations/bridge.py", "products.alerts.migrations.bridge", id="A4 bridge"),
    ],
)
def test_a_relay_of_an_offered_object_is_a_bypass(tmp_path: Path, relay: str, path: str) -> None:
    files = {
        **FILES,
        "core/__init__.py": "",
        "products/crm/facade.py": "",
        "products/alerts/migrations/__init__.py": "",
        relay: f"from {LOGIC} import charge as charge\n",
    }
    repo = committed(tmp_path, files)
    change(repo, {"products/reports/__init__.py": "", "products/reports/x.py": f"from {path} import charge\n"})
    code, out = compare(repo)
    assert code == 1, out
    assert grew(out, "facade-bypass"), out


@needs_extractor
def test_a_swap_of_bypasses_inside_a_package_blocks(tmp_path: Path) -> None:
    # Attacker A, c07: the old bypass moves to the facade and a new one appears; 0.3.0 let the
    # key's count stay. The growth key is the identity, so a new bypass is always new.
    repo = committed(tmp_path, FILES)
    change(
        repo,
        {
            "products/alerts/use.py": "from products.billing.facade import charge\n",
            "products/alerts/more.py": f"from {LOGIC} import charge\n",
        },
    )
    code, out = compare(repo)
    assert code == 1, out
    assert grew(out, "facade-bypass"), out


@needs_extractor
def test_an_exception_for_an_old_bypass_frees_no_slot_for_a_new_one(tmp_path: Path) -> None:
    # A6: an exception for old debt, and a new bypass next to it; under 0.3.0 CI passed it.
    repo = committed(tmp_path, FILES)
    exceptions = (
        "schema = 1\n\n[[exception]]\nrule = 'facade-bypass'\n"
        f"match = {{ 'dst.symbol' = '{LOGIC}.charge', 'src.module' = 'products.alerts.use', 'edge.kind' = 'import' }}\n"
        "reason = 'legacy caller'\nowners = ['@team']\nscope = 'prod'\nreview_by = 2099-01-01\n"
    )
    change(repo, {"hoglint.exceptions.toml": exceptions, "products/alerts/more.py": f"from {LOGIC} import charge\n"})
    hoglint(repo, "check", "--write-ledger")
    git_in(repo, "add", "-A")
    code, out = compare(repo)
    assert code == 1, out
    assert grew(out, "facade-bypass"), out


@needs_extractor
def test_adding_an_export_admits_its_old_callers_and_still_blocks_a_new_one(tmp_path: Path) -> None:
    # The verdict change Codex named: the export makes the old internal imports of `secret`
    # bypasses. Their files are untouched, so growth admits them for review; the change owes no
    # removal record, since the coupling left public-surface for facade-bypass.
    repo = committed(tmp_path, FILES)
    facade = FILES["products/billing/facade.py"] + f"from {LOGIC} import secret as secret\n"
    change(repo, {"products/billing/facade.py": facade})
    # Before the ledger records them, the head check asks for that (`ledger-moved`), as `check`
    # does; it does not call the admitted rows new findings.
    code, out = compare(repo)
    assert code == 1, out
    assert "an export this change adds makes findings" in out
    head_check = out[out.index("\nhoglint: ") :]
    assert "moved, and hoglint.ledger records the old place" in head_check, out
    assert "facade-bypass:" not in head_check, out
    assert "moved  facade-bypass" in head_check, out
    written = hoglint(repo, "check", "--write-ledger")
    assert written.returncode == 0, written.stdout + written.stderr
    git_in(repo, "add", "-A")
    code, out = compare(repo)
    assert code == 0, out
    assert "an export this change adds makes findings" in out
    assert "facade-bypass" in out
    assert "removal records" not in out
    change(repo, {"products/alerts/more.py": f"from {LOGIC} import secret\n"})
    hoglint(repo, "check", "--write-ledger", "--record-growth")
    git_in(repo, "add", "-A")
    code, out = compare(repo)
    assert code == 1, out
    assert grew(out, "facade-bypass"), out


# ── core-internals: core takes no new product internal, its tests included (lock D) ──

REEXPORT = {
    "core/__init__.py": "",
    "core/models.py": f"from {LOGIC} import secret as secret\n",
    "core/api.py": "from core.models import secret\n",
}


@needs_extractor
def test_core_taking_a_new_product_internal_blocks(tmp_path: Path) -> None:
    repo = committed(tmp_path, {**FILES, **REEXPORT})
    change(repo, {"core/views.py": f"from {LOGIC} import refund\n"})
    code, out = compare(repo)
    assert code == 1, out
    assert grew(out, "core-internals"), out


@needs_extractor
def test_a_core_re_export_respelled_to_the_product_path_is_the_same_coupling(tmp_path: Path) -> None:
    # Replay, Nov (PostHog #128210): judged at the origin, nothing new was taken.
    repo = committed(tmp_path, {**FILES, **REEXPORT})
    change(repo, {"core/api.py": f"from {LOGIC} import secret\n"})
    hoglint(repo, "check", "--write-ledger")
    git_in(repo, "add", "-A")
    code, out = compare(repo)
    assert code == 0, out


@needs_extractor
def test_a_new_use_of_a_core_re_export_of_a_product_internal_blocks(tmp_path: Path) -> None:
    repo = committed(tmp_path, {**FILES, **REEXPORT})
    change(repo, {"core/views.py": "from core.models import secret\n"})
    code, out = compare(repo)
    assert code == 1, out
    assert grew(out, "core-internals"), out


@needs_extractor
def test_a_new_use_of_a_core_re_export_of_an_exported_object_is_a_bypass(tmp_path: Path) -> None:
    # 0.3.0 let it pass: a core re-export of an object the facade exports was no internal. It is
    # a second way to the object, so it is facade-bypass's now; the fix is the facade's name.
    files = {**FILES, **REEXPORT, "core/models.py": "from products.billing.facade import charge as charge\n"}
    repo = committed(tmp_path, {**files, "core/api.py": "X = 1\n"})
    change(repo, {"core/views.py": "from core.models import charge\n"})
    code, out = compare(repo)
    assert code == 1, out
    assert grew(out, "facade-bypass"), out
    assert not grew(out, "core-internals"), out


@needs_extractor
def test_a_module_whose_facade_exports_one_name_is_no_free_pass_for_core(tmp_path: Path) -> None:
    # D3: core takes the module object `logic` through a core re-export; the facade exports one of
    # its names (`charge`). 0.3.0 dropped the row from lock D for the offer and judged it nowhere.
    files = {**FILES, **REEXPORT, "core/report.py": "from products.billing import logic as billing_logic\n"}
    repo = committed(tmp_path, files)
    change(
        repo,
        {
            "core/new_mod.py": "from core.report import billing_logic\n\n\ndef go():\n    return billing_logic.secret()\n"
        },
    )
    code, out = compare(repo)
    assert code == 1, out
    assert grew(out, "facade-bypass"), out


@needs_extractor
def test_a_core_test_s_coupling_does_not_pay_for_one_in_production_code(tmp_path: Path) -> None:
    # D8: the test drops its import of `secret`, and production code takes it.
    files = {**FILES, "core/__init__.py": "", "core/test_api.py": f"import os\nfrom {LOGIC} import secret\n"}
    repo = committed(tmp_path, files)
    change(repo, {"core/test_api.py": "import os\n", "core/api.py": f"from {LOGIC} import secret\n"})
    hoglint(repo, "check", "--write-ledger")
    git_in(repo, "add", "-A")
    code, out = compare(repo)
    assert code == 1, out
    assert grew(out, "core-internals"), out


@needs_extractor
def test_a_core_test_s_dotted_paths_are_not_judged_and_its_import_is(tmp_path: Path) -> None:
    # The PostHog preset's shape (D143): a patch target names where the name is looked up, never an
    # export, so no dotted path in a test is judged, by literal or through a constant; 0.3.0 skipped
    # them too. A test's import stays judged (the owner, Dec 1: core tests are covered).
    config = CONFIG.replace(
        'and src.package != dst.package and dst.tier == \'product\'"\nendpoint = "origin"\nuses_at_import = true\n'
        "offered = false",
        "and src.package != dst.package and dst.tier == 'product' and not (edge.kind == 'dotted-path' and 'test' in "
        'edge.context)"\nendpoint = "origin"\nuses_at_import = true\noffered = false',
    )
    assert config != CONFIG
    files = {**FILES, "hoglint.toml": config, "core/__init__.py": ""}
    repo = committed(tmp_path, files)
    test = (
        "from importlib import import_module\nfrom unittest.mock import patch\n\n"
        f"from {LOGIC} import secret\n\nREFUND = '{LOGIC}.refund'\n\n\n"
        "def test_it():\n    import_module('products.billing.tools')\n\n\n"
        f"@patch(REFUND)\n@patch('{LOGIC}.secret')\ndef test_patched(refund, patched):\n    assert secret\n"
    )
    change(repo, {"core/test_new.py": test})
    code, out = compare(repo)
    assert code == 1, out
    assert grew(out, "core-internals"), out
    assert f"core-internals {LOGIC}.secret import core True: 0 -> 1" in out
    assert "dotted-path core True" not in out, out


@needs_extractor
def test_a_product_file_moved_into_core_is_an_admitted_move_for_review(tmp_path: Path) -> None:
    # Codex named the verdict change: 0.3.0's lock D admitted a move only when the base row was
    # core. Ordinary move admission admits the coupling the moved file had (D135), and lists it
    # for a person's review.
    repo = committed(tmp_path, {**FILES, "core/__init__.py": ""})
    git_in(repo, "mv", "products/alerts/other.py", "core/other.py")
    hoglint(repo, "check", "--write-ledger", "--base", "base")
    git_in(repo, "add", "-A")
    _, out = compare(repo)
    assert not grew(out, "core-internals"), out
    assert "admitted moves (review)" in out
    assert f"core-internals {LOGIC}.secret import core" in out


# ── public-surface with removal records: won ground stays won (lock C) ──


@needs_extractor
def test_won_ground_needs_its_record_and_keeps_it(tmp_path: Path) -> None:
    repo = committed(tmp_path, FILES)
    # The change removes alerts' only use of `secret`: the ledger owes a removal record.
    change(repo, {"products/alerts/other.py": None})
    code, out = compare(repo)
    assert code == 1, out
    assert "removal records the ledger must keep" in out
    assert "hoglint check --write-ledger --base base" in out
    hook = hoglint(repo, "check", "--index")
    assert hook.returncode == 1, hook.stdout
    assert "removal records" in hook.stdout, hook.stdout
    written = hoglint(repo, "check", "--write-ledger")
    assert written.returncode == 0, written.stdout + written.stderr
    assert RECORD in (repo / "hoglint.ledger").read_text()
    git_in(repo, "add", "-A")
    assert hoglint(repo, "check", "--index").returncode == 0
    code, out = compare(repo)
    assert code == 0, out
    git_in(repo, "commit", "-qm", "remove")
    git_in(repo, "branch", "-f", "won")
    # The use comes back: blocked against the base record.
    change(repo, {"products/alerts/other.py": f"from {LOGIC} import secret\n"})
    code, out = compare(repo, "won")
    assert code == 1, out
    assert "comes back" in out, out
    # Codex: dropping the record in the same change does not help; the record is missing too.
    ledger = (repo / "hoglint.ledger").read_text()
    change(repo, {"hoglint.ledger": ledger.replace(RECORD + "\n", "")})
    code, out = compare(repo, "won")
    assert code == 1, out
    assert "comes back" in out, out
    assert "removal records the ledger must keep" in out, out
    # `ledger shrink` never drops a record.
    git_in(repo, "checkout", "-q", "won", "--", ".")
    git_in(repo, "rm", "-q", "--cached", "products/alerts/other.py")
    (repo / "products/alerts/other.py").unlink()
    hoglint(repo, "ledger", "shrink")
    assert RECORD in (repo / "hoglint.ledger").read_text()


@needs_extractor
def test_the_line_scope_leaves_removal_records_to_compare(tmp_path: Path) -> None:
    # A commit that removes a coupling owes a removal record: `check --index --lines` does not judge
    # it, `check --index` and `compare` block until the ledger keeps it.
    repo = committed(tmp_path, FILES)
    change(repo, {"products/alerts/other.py": None})
    scoped = hoglint(repo, "check", "--index", "--lines")
    assert scoped.returncode == 0, scoped.stdout + scoped.stderr
    assert "removal record" not in scoped.stdout
    assert hoglint(repo, "check", "--index").returncode == 1
    code, out = compare(repo)
    assert code == 1, out
    assert "removal records the ledger must keep" in out


def won(tmp_path: Path, files: dict[str, str] | None = None) -> Path:
    """A repo whose branch `won` removed alerts' use of `secret` and holds its record."""
    repo = committed(tmp_path, {**FILES, "products/billing/admin.py": f"from {LOGIC} import secret\n", **(files or {})})
    change(repo, {"products/alerts/other.py": None})
    assert hoglint(repo, "check", "--write-ledger").returncode == 0
    assert RECORD in (repo / "hoglint.ledger").read_text()
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "remove")
    git_in(repo, "branch", "won")
    return repo


@needs_extractor
@pytest.mark.parametrize(
    "spelling",
    [
        # BC3 (Dec 1): 0.3.0 keyed the record on the spelling.
        pytest.param("from products.billing.admin import secret\n", id="internal alias"),
        pytest.param(f"from importlib import import_module\n\nimport_module('{LOGIC}.secret')\n", id="kind switch"),
        pytest.param(f"from products.billing.helpers import secret\n", id="new re-export in the target"),
    ],
)
def test_a_comeback_under_another_spelling_blocks(tmp_path: Path, spelling: str) -> None:
    repo = won(tmp_path)
    change(
        repo,
        {
            "products/billing/helpers.py": f"from {LOGIC} import secret as secret\n",
            "products/alerts/again.py": spelling,
        },
    )
    code, out = compare(repo, "won")
    assert code == 1, out
    assert "comes back" in out, out
    assert f"{LOGIC}.secret" in out, out


@needs_extractor
def test_a_comeback_through_a_module_import_blocks(tmp_path: Path) -> None:
    # BC3: the record names `tools.helper`; the comeback names the module.
    repo = committed(tmp_path, {**FILES, "products/alerts/tools_use.py": "from products.billing.tools import helper\n"})
    change(repo, {"products/alerts/tools_use.py": None})
    assert hoglint(repo, "check", "--write-ledger").returncode == 0
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "remove")
    change(
        repo,
        {"products/alerts/again.py": "from products.billing import tools\n\n\ndef go():\n    return tools.helper()\n"},
    )
    code, out = compare(repo, "HEAD")
    assert code == 1, out
    assert "comes back" in out, out


@needs_extractor
def test_moving_the_ledger_file_keeps_the_base_records(tmp_path: Path) -> None:
    # BC2 (Dec 1): compare read the base ledger at the head's path, so a moved ledger had no records.
    repo = won(tmp_path)
    ledger = (repo / "hoglint.ledger").read_text()
    git_in(repo, "rm", "-q", "hoglint.ledger")
    config = CONFIG + '\n[ledger]\nfile = "tools/hoglint.ledger"\n'
    change(
        repo,
        {
            "hoglint.toml": config,
            "tools/hoglint.ledger": ledger,
            "products/alerts/more.py": f"from {LOGIC} import secret\n",
        },
    )
    code, out = compare(repo, "won")
    assert code == 1, out
    assert "comes back" in out, out


@needs_extractor
def test_two_changes_that_pass_alone_fail_merged(tmp_path: Path) -> None:
    # BC6 (Dec 1): one change removes the last use with its record, the other adds a use. The
    # merge result, as the queue tests it, holds the record and the use.
    repo = committed(tmp_path, FILES)
    change(repo, {"products/alerts/other.py": None})
    assert hoglint(repo, "check", "--write-ledger").returncode == 0
    ledger = (repo / "hoglint.ledger").read_text()
    assert RECORD in ledger
    change(repo, {"hoglint.ledger": ledger, "products/alerts/more.py": f"from {LOGIC} import secret\n"})
    code, out = compare(repo)
    assert code == 1, out
    assert "a removal record this change adds names a coupling the code still has" in out, out


@needs_extractor
def test_a_comeback_needs_an_exception_that_names_the_whole_coupling(tmp_path: Path) -> None:
    repo = won(tmp_path)
    entry = (
        "schema = 1\n\n[[exception]]\nrule = 'public-surface'\nmatch = {{ {match} }}\n"
        "reason = 'needed back'\nowners = ['@billing']\nscope = 'prod'\nreview_by = 2099-01-01\n"
    )
    partial = entry.format(match=f"'dst.symbol' = '{LOGIC}.secret'")
    change(repo, {"hoglint.exceptions.toml": partial, "products/alerts/more.py": f"from {LOGIC} import secret\n"})
    code, out = compare(repo, "won")
    assert code == 1, out
    assert "matches every identity column" in out, out
    exact = entry.format(
        match=f"'dst.symbol' = '{LOGIC}.secret', 'src.module' = 'products.alerts.more', 'edge.kind' = 'import'"
    )
    change(repo, {"hoglint.exceptions.toml": exact})
    code, out = compare(repo, "won")
    assert code == 0, out
    assert RECORD in (repo / "hoglint.ledger").read_text()


@needs_extractor
def test_write_ledger_with_a_base_repairs_a_commit_that_skipped_its_record(tmp_path: Path) -> None:
    repo = committed(tmp_path, FILES)
    change(repo, {"products/alerts/other.py": None})
    git_in(repo, "commit", "-qm", "remove without a record")
    # HEAD already has 0, so against HEAD nothing is owed; against the branch's base it is.
    assert hoglint(repo, "check", "--write-ledger").returncode == 0
    assert RECORD not in (repo / "hoglint.ledger").read_text()
    assert hoglint(repo, "check", "--write-ledger", "--base", "base").returncode == 0
    assert RECORD in (repo / "hoglint.ledger").read_text()


# ── public-surface with clean packages: a package with no crossing keeps none (lock B) ──


@needs_extractor
def test_a_clean_package_s_first_crossing_blocks(tmp_path: Path) -> None:
    repo = committed(tmp_path, {**FILES, "products/clean/__init__.py": "", "products/clean/logic.py": "X = 1\n"})
    change(repo, {"products/clean/logic.py": f"from {LOGIC} import secret\n"})
    code, out = compare(repo)
    assert code == 1, out
    assert "clean had no public-surface row at the base" in out, out


@needs_extractor
def test_a_dirty_package_may_take_a_crossing_no_export_offers(tmp_path: Path) -> None:
    repo = committed(tmp_path, FILES)
    change(repo, {"products/alerts/more.py": f"from {LOGIC} import refund\n"})
    code, out = compare(repo)
    assert code == 0, out
    assert "new crossings, by target" in out
    assert "billing [no owners]: products/alerts/more.py:1 uses products.billing.logic.refund" in out


@needs_extractor
def test_a_pure_rename_passes_and_a_rename_plus_a_bypass_blocks(tmp_path: Path) -> None:
    repo = committed(tmp_path, FILES)
    git_in(repo, "mv", "products/alerts/use.py", "products/alerts/uses.py")
    hoglint(repo, "check", "--write-ledger")
    git_in(repo, "add", "-A")
    assert compare(repo)[0] == 0
    change(repo, {"products/alerts/uses.py": f"from {LOGIC} import charge\nfrom {LOGIC} import refund as r\n"})
    change(repo, {"products/alerts/more.py": f"from {LOGIC} import charge\n"})
    code, out = compare(repo)
    assert code == 1, out
    assert grew(out, "facade-bypass"), out


@needs_extractor
def test_a_duplicate_of_a_coupling_the_file_already_has_passes(tmp_path: Path) -> None:
    # Replay, Nov (duplicates): one more import of a name the file already imports adds a
    # statement and no coupling.
    files = {**FILES, **REEXPORT, "core/api.py": f"from {LOGIC} import secret\n"}
    repo = committed(tmp_path, files)
    again = "\n\ndef again():\n    from products.billing.logic import {names}\n"
    change(
        repo,
        {
            "products/alerts/use.py": FILES["products/alerts/use.py"] + again.format(names="charge"),
            "core/api.py": files["core/api.py"] + again.format(names="secret"),
        },
    )
    code, out = compare(repo)
    assert code == 0, out


@needs_extractor
def test_a_base_whose_config_still_has_locks_reads_during_the_upgrade(tmp_path: Path) -> None:
    # The base's config is history, read for its ledger path and its policy; only the config being
    # checked must drop `[locks]`.
    repo = committed(tmp_path, FILES)
    locks = "\n[locks]\ncrossings = ['public-surface']\nbypass = ['public-surface']\ncore = { tier = 'core' }\n"
    change(repo, {"hoglint.toml": CONFIG + locks})
    git_in(repo, "commit", "-qm", "the config of 0.3.0")
    git_in(repo, "branch", "-f", "base")
    change(repo, {"hoglint.toml": CONFIG})
    written = hoglint(repo, "check", "--write-ledger", "--record-growth")
    assert written.returncode == 0, written.stdout + written.stderr
    git_in(repo, "add", "-A")
    code, out = compare(repo)
    assert code == 0, out
    change(repo, {"hoglint.toml": CONFIG + locks})
    staged = hoglint(repo, "check", "--index")
    assert staged.returncode == 2, staged.stdout + staged.stderr
    assert "`[locks]` is gone" in staged.stderr, staged.stdout + staged.stderr


def test_summaries_of_protocols_6_and_7_read_with_no_removals() -> None:
    data = json.loads(json.dumps(ScanSummary().to_json()))
    del data["removals"]
    for protocol in (6, 7):
        data["protocol"] = protocol
        assert ScanSummary.from_json(data).removals is None
    data["protocol"] = 5
    with pytest.raises(ProtocolError):
        ScanSummary.from_json(data)
