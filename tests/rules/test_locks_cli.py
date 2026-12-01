"""The four locks through `compare` and the hook, on a small git repo (hoglint/ledger/locks.py)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hoglint.cli import BaseEngines, Commands, EngineInstalls, LockPin
from hoglint.ledger.envelope import EngineError
from hoglint.ledger.scan import ProtocolError, ScanSummary
from native.test_offers import CONFIG, FILES

from rules.test_compare import git_in, hoglint, needs_extractor, write_files

RECORD = "removed:public-surface\tproducts.billing.logic.secret\timport\talerts\t1"


def committed(tmp_path: Path, files: dict[str, str]) -> Path:
    """A repo whose one commit, on branch `base`, holds `files`."""
    repo = tmp_path / "repo"
    write_files(repo, files)
    git_in(repo, "init", "-q")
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


@needs_extractor
def test_compare_blocks_a_new_bypass_of_an_exact_export_and_names_the_export(tmp_path: Path) -> None:
    repo = committed(tmp_path, FILES)
    change(repo, {"products/alerts/more.py": "from products.billing.logic import charge\n"})
    code, out = compare(repo)
    assert code == 1, out
    assert "lock A" in out
    assert "is products.billing.facade.charge" in out


@needs_extractor
def test_compare_blocks_a_module_import_used_for_an_exported_function(tmp_path: Path) -> None:
    # Codex hole 1: `from products.billing import logic` and `logic.charge()`.
    repo = committed(tmp_path, FILES)
    change(
        repo,
        {"products/alerts/more.py": "from products.billing import logic\n\n\ndef go():\n    return logic.charge()\n"},
    )
    code, out = compare(repo)
    assert code == 1, out
    assert "lock A" in out and "is products.billing.facade.charge" in out


@needs_extractor
def test_compare_lets_a_dirty_package_take_a_crossing_no_export_offers(tmp_path: Path) -> None:
    repo = committed(tmp_path, FILES)
    change(repo, {"products/alerts/more.py": "from products.billing.logic import secret as again\n"})
    code, out = compare(repo)
    assert code == 0, out
    assert "lock " not in out.replace("locks judged", "")


@needs_extractor
def test_compare_blocks_a_clean_package_s_first_crossing(tmp_path: Path) -> None:
    repo = committed(tmp_path, {**FILES, "products/clean/__init__.py": "", "products/clean/logic.py": "X = 1\n"})
    change(repo, {"products/clean/logic.py": "from products.billing.logic import secret\n"})
    code, out = compare(repo)
    assert code == 1, out
    assert "lock B" in out and "clean had none at the base" in out


@needs_extractor
def test_compare_blocks_core_taking_a_product_internal(tmp_path: Path) -> None:
    files = {**FILES, "core/__init__.py": "", "core/api.py": "from products.billing.facade import charge\n"}
    repo = committed(tmp_path, files)
    change(
        repo, {"core/api.py": "from products.billing.facade import charge\nfrom products.billing.logic import secret\n"}
    )
    code, out = compare(repo)
    assert code == 1, out
    assert "lock D" in out


REEXPORT = {
    "core/__init__.py": "",
    "core/models.py": "from products.billing.logic import secret as secret\n",
    "core/api.py": "from core.models import secret\n",
}


@needs_extractor
def test_a_core_re_export_respelled_to_the_product_path_is_the_same_coupling(tmp_path: Path) -> None:
    # Replay, Nov (PostHog #128210): core imported a product model through `posthog.models`, then
    # from the product's own path. Judged at the origin, nothing new was taken.
    repo = committed(tmp_path, {**FILES, **REEXPORT})
    change(repo, {"core/api.py": "from products.billing.logic import secret\n"})
    code, out = compare(repo)
    assert code == 0, out
    assert "lock D" not in out


@needs_extractor
def test_a_new_use_of_a_core_re_export_of_a_product_internal_blocks(tmp_path: Path) -> None:
    repo = committed(tmp_path, {**FILES, **REEXPORT})
    change(repo, {"core/views.py": "from core.models import secret\n"})
    code, out = compare(repo)
    assert code == 1, out
    assert "lock D" in out and "core/views.py:1 uses products.billing.logic.secret" in out


@needs_extractor
def test_a_new_use_of_a_core_re_export_of_an_exported_object_passes(tmp_path: Path) -> None:
    # The facade hands `charge` to core, so it is no internal, whatever module core names.
    files = {**FILES, **REEXPORT, "core/models.py": "from products.billing.facade import charge as charge\n"}
    repo = committed(tmp_path, {**files, "core/api.py": "X = 1\n"})
    change(repo, {"core/views.py": "from core.models import charge\n"})
    code, out = compare(repo)
    assert code == 0, out


@needs_extractor
def test_won_ground_needs_its_record_and_keeps_it(tmp_path: Path) -> None:
    repo = committed(tmp_path, FILES)
    # The change removes alerts' only use of `secret`: the ledger owes a removal record.
    change(repo, {"products/alerts/other.py": None})
    code, out = compare(repo)
    assert code == 1, out
    assert "removal records the ledger must keep" in out and "hoglint check --write-ledger --base base" in out
    hook = hoglint(repo, "check", "--index")
    assert hook.returncode == 1 and "removal records" in hook.stdout, hook.stdout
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
    change(repo, {"products/alerts/other.py": "from products.billing.logic import secret\n"})
    code, out = compare(repo, "won")
    assert code == 1 and "lock C" in out, out
    # Codex: dropping the record in the same change does not help; the record is missing too.
    ledger = (repo / "hoglint.ledger").read_text()
    change(repo, {"hoglint.ledger": ledger.replace(RECORD + "\n", "")})
    code, out = compare(repo, "won")
    assert code == 1 and "lock C" in out and "removal records the ledger must keep" in out, out
    # `ledger shrink` never drops a record.
    git_in(repo, "checkout", "-q", "won", "--", ".")
    git_in(repo, "rm", "-q", "--cached", "products/alerts/other.py")
    (repo / "products/alerts/other.py").unlink()
    hoglint(repo, "ledger", "shrink")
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


@needs_extractor
def test_the_change_that_adds_the_locks_is_judged_under_its_own_policy(tmp_path: Path) -> None:
    # The pin PR: the base has no locks, so both sides run under the head's engine and policy.
    without = CONFIG[: CONFIG.index("[locks]")]
    repo = committed(tmp_path, {**FILES, "hoglint.toml": without})
    change(repo, {"hoglint.toml": CONFIG, "products/alerts/more.py": "from products.billing.logic import charge\n"})
    code, out = compare(repo)
    assert code == 1 and "lock A" in out, out
    assert "locks judged under the head policy on both sides" in out


def test_a_summary_of_protocol_6_reads_with_no_locks() -> None:
    data = json.loads(json.dumps(ScanSummary().to_json()))
    data["protocol"] = 6
    del data["locks"]
    assert ScanSummary.from_json(data).locks is None
    data["protocol"] = 5
    with pytest.raises(ProtocolError):
        ScanSummary.from_json(data)


@needs_extractor
def test_a_pure_rename_passes_and_a_rename_plus_edit_blocks(tmp_path: Path) -> None:
    repo = committed(tmp_path, FILES)
    git_in(repo, "mv", "products/alerts/use.py", "products/alerts/uses.py")
    assert compare(repo)[0] == 0
    change(
        repo,
        {"products/alerts/uses.py": "from products.billing.logic import charge\nfrom products.billing import logic\n"},
    )
    code, out = compare(repo)
    assert code == 1 and "lock A" in out, out


@needs_extractor
def test_a_duplicate_of_a_crossing_the_file_already_has_passes(tmp_path: Path) -> None:
    # Replay, Nov (duplicates): one more import of a name the file already imports, in a
    # function, adds a statement and no coupling.
    files = {**FILES, **REEXPORT, "core/api.py": "from products.billing.logic import secret\n"}
    repo = committed(tmp_path, files)
    again = "\n\ndef again():\n    from products.billing.logic import charge, secret\n"
    change(
        repo,
        {
            "products/alerts/use.py": FILES["products/alerts/use.py"] + again.replace("charge, secret", "charge"),
            "core/api.py": files["core/api.py"] + again.replace("charge, secret", "secret"),
        },
    )
    code, out = compare(repo)
    assert code == 0, out
    assert "lock " not in out.replace("locks judged", "")


@needs_extractor
def test_compare_lists_a_new_crossing_no_lock_blocks_for_the_target_s_owners(tmp_path: Path) -> None:
    repo = committed(tmp_path, FILES)
    change(repo, {"products/alerts/more.py": "from products.billing.logic import secret as again\n"})
    code, out = compare(repo)
    assert code == 0, out
    assert "new crossings, by target" in out
    assert "billing [no owners]: products/alerts/more.py:1 uses products.billing.logic.secret" in out


@needs_extractor
@pytest.mark.parametrize("current, code", [(False, 2), (True, 1)])
def test_base_engine_current_scans_a_base_that_pins_an_old_engine_with_this_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, current: bool, code: int
) -> None:
    # A replay over old commits: the base pins a version no index serves here. Pinned, the base
    # engine cannot run (exit 2); current, both sides run this engine and the locks judge.
    lock = '[[package]]\nname = "hoglint"\nversion = "0.0.1"\n'
    repo = committed(tmp_path, {**FILES, "uv.lock": lock})
    change(repo, {"products/alerts/more.py": "from products.billing.logic import charge\n"})
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(BaseEngines, "installed", staticmethod(lambda: True))
    monkeypatch.setattr(LockPin, "running", staticmethod(lambda: None))
    monkeypatch.setattr(EngineInstalls, "install", lambda *args: (_ for _ in ()).throw(EngineError("no index")))
    work = tmp_path / "work"
    work.mkdir()
    commands = Commands(repo, work)
    try:
        assert commands.compare("base", current_engine=current) == code
    finally:
        commands.snapshots.close()
