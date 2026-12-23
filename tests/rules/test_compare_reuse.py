"""`compare --head` reuses the summaries `check` and `hook warm` store: a pre-commit of a tree, or
a warm of the commit that holds it, then a push of that commit, runs neither the head nor the base
again and checks out no commit. The oracle: the same compare in a store that holds nothing prints
the same text and JSON and exits the same, apart from the lines that say where each summary came
from."""

from __future__ import annotations

import io
import json
import weakref
import contextlib
from pathlib import Path
from typing import Any

import pytest

from hoglint.cli import Runner, Snapshots, main
from hoglint.ledger.listing import WorktreeStatus
from hoglint.model import Graph
from hoglint.native.source import NativeGraphSource

from rules.test_compare import FILES, git_in, needs_extractor, write_files

COMPARE = ("compare", "--base", "base", "--head", "work", "--base-engine", "current")
# The lines and keys that say where a summary came from: the only output reuse may change.
PROVENANCE = ("base summary: ", "head summary: ")


def hoglint_in(repo: Path, *args: str) -> tuple[int, str]:
    """One in-process run: its exit code, stdout and stderr."""
    WorktreeStatus.taken.pop(repo.resolve(), None)
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(["--repo", str(repo), *args])
    return code, out.getvalue() + err.getvalue()


def counting_runs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The tree of each run, each evaluation and each checkout of a commit, from now on."""
    trees: list[str] = []
    run, evaluate, commit = Runner.run, Runner.evaluate, Snapshots.commit

    def counted_run(self: Runner, *args: Any, **kwargs: Any) -> Any:
        trees.append(kwargs.get("tree", "") or "working tree")
        return run(self, *args, **kwargs)

    def counted_evaluate(self: Runner, *args: Any, **kwargs: Any) -> Any:
        trees.append("evaluate")
        return evaluate(self, *args, **kwargs)

    def counted_commit(self: Snapshots, ref: str) -> Any:
        trees.append(f"checkout {ref}")
        return commit(self, ref)

    monkeypatch.setattr(Runner, "run", counted_run)
    monkeypatch.setattr(Runner, "evaluate", counted_evaluate)
    monkeypatch.setattr(Snapshots, "commit", counted_commit)
    return trees


def without_provenance(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.startswith(PROVENANCE))


def json_without_provenance(text: str) -> dict[str, Any]:
    data = json.loads(text)
    for side in ("base", "head"):
        data[side]["source"] = ""
        data[side]["from_store"] = None
    return data


CHANGES = {
    "clean": {"products/billing/logic.py": "def charge():\n    return 2\n"},
    "violation": {"core/api.py": "from products.billing.logic import charge\n"},
}


@needs_extractor
@pytest.mark.parametrize("change", sorted(CHANGES))
# What stores the head's summary before the push: the full pre-commit hook's check of the staged
# tree, or the warm's `warm-head` child after the commit, when the hook stores none.
@pytest.mark.parametrize("stored_by", ["pre-commit", "warm"])
def test_a_push_after_a_pre_commit_or_a_warm_reruns_nothing_and_prints_what_a_full_run_prints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, stored_by: str
) -> None:
    repo = tmp_path / "repo"
    write_files(repo, FILES)
    git_in(repo, "init", "-q")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "warm"))
    assert hoglint_in(repo, "check", "--write-ledger", "--record-growth")[0] == 0
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    git_in(repo, "branch", "base")
    # A check of the base stores the base's summary.
    assert hoglint_in(repo, "check")[0] == 0
    git_in(repo, "checkout", "-qb", "work")
    write_files(repo, CHANGES[change])
    git_in(repo, "add", "-A")
    if stored_by == "pre-commit":
        hoglint_in(repo, "check", "--index", "--lines")
    git_in(repo, "commit", "-qm", change)
    # An unstaged edit: `--head` reads none of it, and the warm stores the commit's tree.
    (repo / "core/api.py").write_text("import products.billing.util\n")
    if stored_by == "warm":
        warmed = tmp_path / "warm-head.json"
        code, said = hoglint_in(
            repo, "warm-head", "--head", git_in(repo, "rev-parse", "HEAD").strip(), "--out", str(warmed)
        )
        assert code == 0, said
        assert json.loads(warmed.read_text()) == {"outcome": "warmed"}

    runs = counting_runs(monkeypatch)
    reused = hoglint_in(repo, *COMPARE)
    reused_json = hoglint_in(repo, *COMPARE, "--json")
    assert runs == [], reused[1]
    assert "head summary: the stored summary " in reused[1]

    full: list[tuple[int, str]] = []
    for name, flags in (("cold-text", ()), ("cold-json", ("--json",))):
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / name))
        full.append(hoglint_in(repo, *COMPARE, *flags))
    assert "head summary: " not in full[0][1]
    # The head and the base run in each cold store; each base run reads a checkout of the base.
    assert len([tree for tree in runs if not tree.startswith("checkout ")]) == 4
    assert len([tree for tree in runs if tree.startswith("checkout ")]) == 2
    assert reused[0] == full[0][0] == reused_json[0] == full[1][0] == (0 if change == "clean" else 1)
    assert without_provenance(reused[1]) == without_provenance(full[0][1])
    assert json_without_provenance(reused_json[1]) == json_without_provenance(full[1][1])


# A rule the head's policy adds: base code under the head's policy then runs in compare.
ADDED_RULE = """
[rules.core-reads-products]
primitive = "entrypoint"
kinds = ["import"]
select = "src.tier == 'core' and dst.tier == 'product'"
ledger = false
"""


@needs_extractor
def test_a_second_push_of_a_policy_change_reruns_nothing_and_prints_what_a_full_run_prints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    write_files(repo, FILES)
    git_in(repo, "init", "-q")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "warm"))
    assert hoglint_in(repo, "check", "--write-ledger", "--record-growth")[0] == 0
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    git_in(repo, "branch", "base")
    assert hoglint_in(repo, "check")[0] == 0
    git_in(repo, "checkout", "-qb", "work")
    write_files(repo, {"hoglint.toml": FILES["hoglint.toml"] + ADDED_RULE, **CHANGES["clean"]})
    git_in(repo, "add", "-A")
    hoglint_in(repo, "check", "--index", "--lines")
    git_in(repo, "commit", "-qm", "policy")

    runs = counting_runs(monkeypatch)
    first = hoglint_in(repo, *COMPARE)
    assert "evaluate" in runs, first[1]
    runs.clear()
    reused = hoglint_in(repo, *COMPARE)
    reused_json = hoglint_in(repo, *COMPARE, "--json")
    assert runs == [], reused[1]

    full: list[tuple[int, str]] = []
    for name, flags in (("cold-text", ()), ("cold-json", ("--json",))):
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / name))
        full.append(hoglint_in(repo, *COMPARE, *flags))
    assert runs.count("evaluate") == 2
    assert "core-reads-products" in full[0][1]
    # The ledger names no policy, so a policy change that moves no line passes the head check.
    assert first[0] == reused[0] == full[0][0] == reused_json[0] == full[1][0] == 0
    assert without_provenance(first[1]) == without_provenance(reused[1]) == without_provenance(full[0][1])
    assert json_without_provenance(reused_json[1]) == json_without_provenance(full[1][1])


@needs_extractor
def test_the_base_under_the_head_policy_never_stands_in_for_the_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A policy edit in the working tree of the base commit: the head and base code under the head's
    policy read the same tree, and only the head's run reads the ledger and the exceptions."""
    repo = tmp_path / "repo"
    write_files(repo, FILES)
    git_in(repo, "init", "-q")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "warm"))
    assert hoglint_in(repo, "check", "--write-ledger", "--record-growth")[0] == 0
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    git_in(repo, "branch", "base")
    write_files(repo, {"hoglint.toml": FILES["hoglint.toml"] + ADDED_RULE})
    compare = ("compare", "--base", "base", "--base-engine", "current")
    runs = counting_runs(monkeypatch)
    first = hoglint_in(repo, *compare)
    # The head's summary, stored first, has the same tree, engine and policy: it is not read for the base.
    assert "evaluate" in runs, first[1]

    runs.clear()
    again = hoglint_in(repo, *compare)
    assert runs == [], again[1]
    assert "head summary: the stored summary " in again[1]
    assert without_provenance(first[1]) == without_provenance(again[1])


def graphs_alive_at_each_link(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """For each graph linked from now on, how many graphs linked before it are still alive when
    its link starts."""
    linked: list[weakref.ref[Graph]] = []
    alive: list[int] = []
    build_fresh = NativeGraphSource.build_fresh

    def counted(self: NativeGraphSource, *args: Any, **kwargs: Any) -> Graph:
        alive.append(len([graph for graph in linked if graph() is not None]))
        graph = build_fresh(self, *args, **kwargs)
        linked.append(weakref.ref(graph))
        return graph

    monkeypatch.setattr(NativeGraphSource, "build_fresh", counted)
    return alive


# A `[discovery]` change: the graph key and the policy both move.
EXCLUDED = FILES["hoglint.toml"].replace("[discovery]\n", '[discovery]\nexclude = ["nowhere/**"]\n')
# The head commit of each case, and how many graphs compare links for it with no stored summary.
PUSHED = {
    # The same policy: the head, then the base.
    "code": (CHANGES["clean"], 2),
    # A rule the head adds keeps every input of the graph: the head under the base policy reads the
    # head's graph, then the base and the base under the head's policy link.
    "rule": ({"hoglint.toml": FILES["hoglint.toml"] + ADDED_RULE, **CHANGES["clean"]}, 3),
    # Four graphs, one per scan.
    "discovery": ({"hoglint.toml": EXCLUDED, **CHANGES["clean"]}, 4),
    # No source changes, so head code under the base policy has the base scan's key and is the base
    # scan: the head, that scan, and the base under the head's policy.
    "policy only": ({"hoglint.toml": EXCLUDED}, 3),
}


@needs_extractor
@pytest.mark.parametrize("pushed", sorted(PUSHED))
def test_compare_frees_each_graph_before_it_links_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pushed: str
) -> None:
    """A push whose warm missed runs compare's scans in one process, up to four links, and a graph
    is about as large as a whole run's peak. Each scan reads its own graph, so no graph may be
    alive when the next one links."""
    repo = tmp_path / "repo"
    write_files(repo, FILES)
    git_in(repo, "init", "-q")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "setup"))
    assert hoglint_in(repo, "check", "--write-ledger", "--record-growth")[0] == 0
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    git_in(repo, "branch", "base")
    git_in(repo, "checkout", "-qb", "work")
    files, links = PUSHED[pushed]
    write_files(repo, files)
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", pushed)
    # No summary in the store, as after a missed warm.
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "push"))
    alive = graphs_alive_at_each_link(monkeypatch)
    code, said = hoglint_in(repo, *COMPARE, "--json")
    assert code == 0, said
    assert alive == [0] * links
    # The head ran and the base scan ran: neither came from the store, though compare keeps no
    # run result of either.
    report = json.loads(said)
    assert (report["head"]["from_store"], report["base"]["from_store"]) == (False, False)
    # With no source change, the scan of head code under the base policy stood in for the base
    # scan, and the base's source says so, not that the full base scan ran.
    stood_in = report["base"]["source"].startswith("head code is base code")
    assert stood_in == (pushed == "policy only"), report["base"]["source"]


@needs_extractor
def test_the_head_run_stands_in_for_the_base_scan_when_head_code_is_base_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A push that changes no input under the same policy: head code is base code. A source the run
    cannot read keeps the head's summary out of the store, so no stored summary stands in for the
    base either, and the head's own run is the base. The base's source and provenance are the
    head's: no base scan ran, and nothing came from the store."""
    repo = tmp_path / "repo"
    write_files(repo, FILES)
    (repo / "products/alerts/notes.py").write_bytes(b"NAME = '\xe9'\n")
    git_in(repo, "init", "-q")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "setup"))
    hoglint_in(repo, "check", "--write-ledger", "--record-growth")
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    git_in(repo, "branch", "base")
    git_in(repo, "checkout", "-qb", "work")
    write_files(repo, {"README.md": "Not a source.\n"})
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "readme")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "push"))
    runs = counting_runs(monkeypatch)
    _, said = hoglint_in(repo, *COMPARE, "--json")
    report = json.loads(said)
    assert report["base"]["source"].startswith("head code is base code"), said
    assert (report["head"]["from_store"], report["base"]["from_store"]) == (False, False)
    # Only the head ran.
    assert runs == [git_in(repo, "rev-parse", "work^{tree}").strip()], said
