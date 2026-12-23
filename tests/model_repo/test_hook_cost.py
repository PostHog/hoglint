"""Work a staged check can rule out from the two immutable git trees."""

import sys
import subprocess
from pathlib import Path

import pytest

from hoglint import cli, run_inputs

from model_repo.recording import full_check_only
from model_repo.test_hook_lines import (
    base as base,  # noqa: PLC0414
    hook,
    repo as repo,  # noqa: PLC0414
)
from model_repo.test_hook_output import git, write


@pytest.fixture(autouse=True)
def full_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests judge the full check's reuse of stored answers, never the quick check."""
    full_check_only(monkeypatch)


def test_hook_imports() -> None:
    script = """import sys
import hoglint.cli
assert not {'hoglint.ci.report', 'hoglint.ci.facts', 'yaml'}.intersection(sys.modules)
"""
    subprocess.run([sys.executable, "-c", script], check=True)


def test_same_policy(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write(repo, "notes.txt", "unrelated")
    git(repo, "add", "-A")
    expected = hook(repo)
    assert expected[0] == 0
    monkeypatch.setattr(cli.Snapshots, "ledger_at", lambda *args: pytest.fail("read unchanged ledger"))
    monkeypatch.setattr(cli.Commands, "head_policy_hash", lambda *args: pytest.fail("read unchanged policy"))
    assert hook(repo) == expected


def test_unrelated_input(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write(repo, "other.txt", "unrelated")
    git(repo, "add", "-A")
    monkeypatch.setattr(cli.InputDigests, "compute", lambda *args: pytest.fail("hashed unchanged inputs"))
    assert hook(repo)[0] == 0


def test_live_check_reads_staged_policy_once(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.RunMemo, "lookup", lambda *args: None)
    loads = []
    original = cli.load_config

    def load(*args, **kwargs):
        if not kwargs.get("historical"):
            loads.append("config")
        return original(*args, **kwargs)

    reads = []
    read = cli.LedgerFile.read

    def read_once(path):
        reads.append(path)
        return read(path)

    # The command loads a policy root's config through `RunLoads`; a load past it counts too.
    monkeypatch.setattr(cli, "load_config", load)
    monkeypatch.setattr(run_inputs, "load_config", load)
    monkeypatch.setattr(cli.LedgerFile, "read", staticmethod(read_once))
    assert hook(repo)[0] == 0
    assert (len(loads), len(reads)) == (1, 1)


def test_changed_target_behind_unchanged_source_link(repo: Path, tmp_path: Path) -> None:
    write(repo, "target.txt", "x = 1")
    (repo / "linked.py").symlink_to("target.txt")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "link")
    write(repo, "target.txt", "x = 2")
    git(repo, "add", "-A")
    commands = cli.Commands(repo, tmp_path)
    snapshots = commands.snapshots
    try:
        tree = snapshots.write_tree()
        head = snapshots.tree_of("HEAD")
        diff = cli.StagedLines.files(repo, head, tree)
        assert diff.paths == {"target.txt"}
        patterns = cli.RunLoads().patterns(cli.load_config(repo)).patterns
        digests = cli.InputDigests(tmp_path)
        before = digests.of(repo, head, patterns)
        cached = cli.InputDigests(tmp_path)
        assert cached.of(repo, head, patterns) == before
        assert not cached.inherit(head, tree, patterns, diff.paths)
        assert cached.of(repo, tree, patterns) != before
    finally:
        snapshots.close()
        cli.BlobReader.close_all()


def test_quiet_report_does_not_open_providers(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write(repo, "unrelated.txt", "change")
    git(repo, "add", "-A")
    output = tmp_path / "report.json"
    assert hook(repo, "--json-out", str(output))[0] == 0
    monkeypatch.setattr("hoglint.report.ProviderRunner", lambda *args: pytest.fail("opened unused report providers"))
    assert hook(repo, "--json-out", str(output))[0] == 0


def test_successive_unrelated_commits_reuse_head_inputs(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write(repo, "first.txt", "one")
    git(repo, "add", "-A")
    assert hook(repo)[0] == 0
    git(repo, "commit", "-qm", "first")
    write(repo, "second.txt", "two")
    git(repo, "add", "-A")
    monkeypatch.setattr(cli.InputDigests, "compute", lambda *args: pytest.fail("hashed the previous staged tree"))
    assert hook(repo)[0] == 0


def test_quiet_hook_needs_no_complete_listing(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert hook(repo)[0] == 0
    write(repo, "quiet.txt", "text")
    git(repo, "add", "-A")
    output = tmp_path / "quiet.json"
    monkeypatch.setattr(cli.TreeListing, "ls_tree", lambda *args: pytest.fail("asked for every file"))
    assert hook(repo, "--json-out", str(output))[0] == 0


def test_changed_policy_paths_retry_full_listing(repo: Path, tmp_path: Path) -> None:
    assert hook(repo)[0] == 0
    config = repo / "hoglint.toml"
    preset = "tools/hoglint/presets/posthog.toml"
    replacement = "moved [preset].toml"
    (repo / preset).rename(repo / replacement)
    config.write_text(config.read_text().replace(preset, replacement))
    git(repo, "add", "-A")
    output = tmp_path / "policy.json"
    assert hook(repo, "--json-out", str(output))[0] == 0
    expected = output.read_bytes()
    (repo / replacement).rename(repo / "target.toml")
    (repo / replacement).symlink_to("target.toml")
    git(repo, "add", "-A")
    assert hook(repo, "--json-out", str(output))[0] == 0
    assert output.read_bytes() == expected


@pytest.mark.parametrize("change", ["none", "text", "rename", "mode", "link", "extends", "exceptions", "initial"])
def test_staged_reuse_matches_full_reads(repo: Path, tmp_path: Path, change: str) -> None:
    if change == "text":
        write(repo, "unrelated.txt", "change")
    elif change == "rename":
        git(repo, "mv", "posthog/api/routing.py", "posthog/api/moved.py")
    elif change == "mode":
        (repo / "hoglint.ledger").chmod(0o755)
    elif change == "link":
        ledger = repo / "hoglint.ledger"
        ledger.rename(repo / "target.txt")
        ledger.symlink_to("target.txt")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "link")
        write(repo, "target.txt", "# schema=1\n")
    elif change == "extends":
        path = repo / "tools/hoglint/presets/posthog.toml"
        path.write_text(path.read_text() + "\n# edit\n")
    elif change == "exceptions":
        write(repo, "hoglint.exceptions.toml", "schema = 1\n# edit\n")
    elif change == "initial":
        git(repo, "checkout", "--orphan", "initial")
    git(repo, "add", "-A")
    commands = cli.Commands(repo, tmp_path)
    snapshots = commands.snapshots
    try:
        tree = snapshots.write_tree()
        head = snapshots.tree_of("HEAD")
        staged = cli.StagedLines.files(repo, head, tree)
        root, paths = snapshots.policy_of(tree)
        config = cli.load_config(root)
        ledger = cli.LedgerFile.read(root / config.ledger.file)
        reused = commands.check_head(config, ledger, tree, staged, paths)
        assert reused == commands.head_ledger(config)
        assert (reused is ledger) == (change in {"none", "text", "rename"})
        patterns = cli.RunLoads().patterns(config).patterns
        digest = commands.engine.inputs(repo, head, config)
        inherited = commands.engine.digests.inherit(head, tree, patterns, staged.paths)
        if inherited:
            assert digest == cli.InputDigests.compute(cli.TreeListing.of(repo, tree), patterns)
        assert inherited == (change in {"none", "text", "exceptions", "extends"})
    finally:
        snapshots.close()
        cli.BlobReader.close_all()


def test_cold_hook_recomputes_both_trees(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write(repo, "cold.txt", "change")
    git(repo, "add", "-A")
    expected = hook(repo)
    assert expected[0] == 0
    monkeypatch.setenv("HOGLINT_NO_ANSWER_CACHE", "1")
    calls = []
    compute = cli.InputDigests.compute
    read = cli.Commands.head_ledger

    def counted(listing, patterns):
        calls.append("digest")
        return compute(listing, patterns)

    def head(self, config):
        calls.append("ledger")
        return read(self, config)

    monkeypatch.setattr(cli.InputDigests, "compute", staticmethod(counted))
    monkeypatch.setattr(cli.Commands, "head_ledger", head)
    assert hook(repo) == expected
    assert calls.count("ledger") == 1
    assert calls.count("digest") >= 2


def test_policy_hints_are_separate_from_content_answers(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    snapshots = cli.Commands(repo, tmp_path).snapshots
    try:
        tree = snapshots.write_tree()
        with cli.RunStores({}).as_current():
            _, paths = snapshots.policy_of(tree)
        hints = list((cache / "hoglint/policy-hints").glob("*.json"))
        assert len(hints) == 1
        assert cli.policy_hints.get(hints[0].stem) == paths
        with cli.RunStores({"HOGLINT_NO_ANSWER_CACHE": "1"}).as_current():
            assert cli.policy_hints.get(hints[0].stem) is None
    finally:
        snapshots.close()
        cli.BlobReader.close_all()


@pytest.mark.parametrize("change", ["unchanged", "superset", "extends", "data", "link", "brackets"])
def test_narrow_policy_matches_full_read(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    config = repo / "hoglint.toml"
    original = config.read_text()
    data = "products/db_routing.yaml"
    without_data = "".join(line for line in original.splitlines(keepends=True) if data not in line)
    if change == "data":
        config.write_text(without_data)
    elif change == "brackets":
        bracketed = "products/[routing].yaml"
        (repo / data).rename(repo / bracketed)
        config.write_text(original.replace(data, bracketed))
    git(repo, "add", "-A")
    snapshots = cli.Commands(repo, tmp_path).snapshots
    try:
        _, hint = snapshots.policy_of(snapshots.write_tree())
        if change == "superset":
            config.write_text(without_data)
        elif change == "extends":
            write(repo, "added.toml", "schema = 1\n")
            config.write_text(original.replace("extends = [", 'extends = ["added.toml", '))
        elif change == "data":
            config.write_text(original)
        elif change == "link":
            ledger = repo / "hoglint.ledger"
            ledger.rename(repo / "target.txt")
            ledger.symlink_to("target.txt")
        git(repo, "add", "-A")
        tree = snapshots.write_tree()
        complete = cli.TreeListing.ls_tree
        reads = []

        def track(repo, tree):
            reads.append(tree)
            return complete(repo, tree)

        monkeypatch.setattr(cli.TreeListing, "ls_tree", staticmethod(track))

        def read(narrow: bool):
            root, paths = snapshots.policy_of(tree, narrow=narrow)
            contents = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
            return paths, contents, snapshots.policy_blobs.pop(tree)

        actual = read(True)
        assert reads == ([tree] if change in {"extends", "data", "link"} else [])
        assert actual == read(False)
        if change == "superset":
            assert set(hint) - set(actual[0]) == {data}
        elif change == "data":
            assert set(actual[0]) - set(hint) == {data}
        elif change == "brackets":
            assert Path(bracketed) in actual[1]
    finally:
        snapshots.close()
        cli.BlobReader.close_all()


def test_narrow_owners_delegate_unrequested_modules(repo: Path) -> None:
    preset = repo / "tools/hoglint/presets/posthog.toml"
    preset.write_text(preset.read_text() + '\n[[assign]]\nmatch = "other.py"\nset = { owners = ["@other"] }\n')
    owners = cli.ReadTimeOwners(
        cli.load_config(repo), {"first": "first.py", "other": "other.py"}, cli.DirectoryFiles(repo)
    )
    narrowed = owners.for_modules({"first"})
    assert set(narrowed.modules) == {"first"}
    assert owners.of_module("other") == ("@other",)
    assert narrowed.of_module("other") == owners.of_module("other")
