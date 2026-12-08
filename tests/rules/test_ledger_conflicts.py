"""The ledger file names no policy, so two policy changes merge, and a ledger with git's conflict
markers is written again from HEAD's ledger and the scan, never from either side (file.py)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from rules.test_compare import CONFIG, FILES, git_in, hoglint, needs_extractor, write_files

LEDGER_LINE = "public-surface\tproducts.billing.logic.charge\tproducts.alerts.logic\timport\t1\n"
FORGED = "removed:public-surface\tcore\tproducts.billing.logic.refund\t1\n"


def committed(repo: Path) -> None:
    write_files(repo, FILES)
    git_in(repo, "init", "-q", "-b", "master")
    assert hoglint(repo, "check", "--write-ledger", "--record-growth").returncode == 0
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")


@needs_extractor
def test_the_ledger_names_no_policy_and_an_old_policy_token_is_read(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    committed(repo)
    text = (repo / "hoglint.ledger").read_text()
    assert text.splitlines()[1] == "# schema=1"
    (repo / "hoglint.ledger").write_text(text.replace("# schema=1", "# schema=1 policy=0123456789abcdef"))
    checked = hoglint(repo, "check")
    assert checked.returncode == 0, checked.stdout


@needs_extractor
def test_two_branches_that_each_change_the_policy_merge_the_ledger(tmp_path: Path) -> None:
    """Each branch changes the config in its own place and writes the ledger: the ledgers are equal."""
    repo = tmp_path / "repo"
    committed(repo)
    git_in(repo, "checkout", "-qb", "one")
    (repo / "hoglint.toml").write_text(CONFIG.replace('kinds = ["import"]', 'kinds = ["import"]\ndoc = "one"'))
    assert hoglint(repo, "check", "--write-ledger").returncode == 0
    git_in(repo, "commit", "-qam", "one")
    git_in(repo, "checkout", "-q", "master")
    (repo / "hoglint.toml").write_text(CONFIG.replace('"core", "product"]', '"core", "product", "lab"]'))
    assert hoglint(repo, "check", "--write-ledger").returncode == 0
    git_in(repo, "commit", "-qam", "two")
    git_in(repo, "merge", "-q", "--no-edit", "one")
    assert "doc" in (repo / "hoglint.toml").read_text()
    assert "lab" in (repo / "hoglint.toml").read_text()
    checked = hoglint(repo, "check")
    assert checked.returncode == 0, checked.stdout


def conflicted(repo: Path) -> None:
    """A ledger with a conflict whose sides each hold a line no scan writes."""
    text = (repo / "hoglint.ledger").read_text()
    hunk = f"<<<<<<< HEAD\n{FORGED}=======\nstale\tline\t2\n>>>>>>> master\n"
    (repo / "hoglint.ledger").write_text(text + hunk)


@needs_extractor
def test_check_and_compare_say_how_to_resolve_a_conflicted_ledger(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    committed(repo)
    git_in(repo, "branch", "base")
    conflicted(repo)
    way = "take master's hoglint.ledger, then run `hoglint check --write-ledger`, then stage hoglint.ledger."
    checked = hoglint(repo, "check")
    assert checked.returncode == 1
    assert "hoglint.ledger holds git conflict markers." in checked.stdout
    assert way in checked.stdout
    compared = hoglint(repo, "compare", "--base", "base", "--json")
    problems = json.loads(compared.stdout)["check"]["problems"]
    assert [problem["kind"] for problem in problems] == ["ledger-conflict"]
    assert problems[0]["ways"] == [{"safety": "safe", "text": way}]


@needs_extractor
def test_write_ledger_on_a_conflicted_file_keeps_no_line_of_either_side(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    committed(repo)
    expected = (repo / "hoglint.ledger").read_text()
    conflicted(repo)
    written = hoglint(repo, "check", "--write-ledger")
    assert written.returncode == 0, written.stdout
    assert "hoglint.ledger holds git conflict markers: judged against HEAD's ledger" in written.stdout
    assert (repo / "hoglint.ledger").read_text() == expected
    assert hoglint(repo, "check").returncode == 0


@needs_extractor
def test_write_ledger_on_a_conflicted_file_refuses_debt_head_does_not_hold(tmp_path: Path) -> None:
    """A side's line is no reviewed debt: the scan's new line needs a person, as against HEAD."""
    repo = tmp_path / "repo"
    committed(repo)
    (repo / "core" / "api.py").write_text("from products.billing.logic import charge\n")
    new_line = "public-surface\tproducts.billing.logic.charge\tcore.api\timport\t1\n"
    text = (repo / "hoglint.ledger").read_text()
    (repo / "hoglint.ledger").write_text(text + f"<<<<<<< HEAD\n{new_line}=======\n>>>>>>> master\n")
    refused = hoglint(repo, "check", "--write-ledger")
    assert refused.returncode == 1
    assert "not written: the scan adds 1 lines to hoglint.ledger" in refused.stdout
    status = subprocess.run(["git", "-C", str(repo), "diff", "--quiet", "--", "hoglint.ledger"], check=False)
    assert status.returncode == 1  # the conflicted file is left as it was
