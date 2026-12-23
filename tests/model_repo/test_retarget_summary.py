"""A retarget reads its core symbols with no link of its own: a staged check from the summaries
the first run stored, as a fresh link of HEAD would give them, and compare from the graphs its
scans linked."""

from __future__ import annotations

import re
import json
from pathlib import Path
from typing import Any

import pytest

from hoglint.core.memo import MEMO_FILL
from hoglint.native.analysis import NativeAnalysis
from hoglint.native.source import NativeGraphSource
from rules.test_compare_reuse import graphs_alive_at_each_link

from model_repo.recording import record_every_check, without_focus
from model_repo.test_hook_lines import base, hook, repo  # noqa: F401
from model_repo.test_hook_output import git
from model_repo.test_json_output import run_cli


def test_retarget_from_summary(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    record_every_check(monkeypatch)
    # A summary holds its declarations only beside the rule images' line index, which only the
    # change core's test seam writes.
    monkeypatch.setattr(NativeAnalysis, "PARTIAL", True)
    cache = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    assert hook(repo)[0] == 0
    summaries = cache / "hoglint" / "summaries"
    before = list(summaries.glob("*/*/*.json"))
    for name in ("products/legacy/backend/logic/widgets.py", "posthog/api/widget_report.py"):
        path = repo / name
        path.write_text(path.read_text().replace("widget_total", "widget_sum"))
    git(repo, "add", "-A")
    output = tmp_path / "report"
    calls = []
    build = NativeGraphSource.build_core

    def counted(self: NativeGraphSource, *args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        return build(self, *args, **kwargs)

    def check() -> tuple[int, str, bytes]:
        status, text = hook(repo, "--json-out", str(output))
        assert status < 3, text
        return status, text.replace(MEMO_FILL, ""), without_focus(output.read_bytes())

    monkeypatch.setattr(NativeGraphSource, "build_core", counted)
    with monkeypatch.context() as cold:
        cold.setenv("XDG_CACHE_HOME", str(tmp_path / "reference"))
        cold.setenv("HOGLINT_NO_ANSWER_CACHE", "1")
        expected = check()
    assert calls
    calls.clear()
    assert check() == expected
    assert not calls
    # A summary hit has neither live graph. Both sides come from their own snapshots.
    assert check() == expected
    assert not calls

    # Damage just the old declarations. Other sections are still usable.
    for path in before:
        digest = json.loads(path.read_bytes())["sections"]["declarations"]
        (path.parent.parent / "sections" / (digest + ".zst")).write_bytes(b"broken")
    assert check() == expected
    assert len(calls) == 1


def core_links(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The tree of each core link from now on: a `build_core` that no graph the source holds
    serves."""
    trees: list[str] = []
    build_core = NativeGraphSource.build_core

    def counted(self: NativeGraphSource, code_root: Path, config: Any, tree: str = "") -> Any:
        if self.built_core(code_root, config, tree) is None:
            trees.append(tree)
        return build_core(self, code_root, config, tree)

    monkeypatch.setattr(NativeGraphSource, "build_core", counted)
    return trees


# `widget_total` renamed with every importer: each line on it moves to `widget_sum`.
RENAMED = re.compile(r"\bwidget_total\b")
PRESET = "tools/hoglint/presets/posthog.toml"
# The head of each case, beside the rename, and for each graph compare links, how many graphs
# linked before it are alive. The preset has a level a group claims, so the head's run result, which
# holds the head's graph, stays until the files that stop being watched are read; nothing else may.
PUSHED = {
    # The same policy: the head, the base, then base code under the head's policy for the level.
    "code": ("", [0, 1, 1]),
    # A rule's doc edited: the policy moves and the graphs do not, but the packs' policy files are
    # read from each scan's own policy root, so each of the four scans links its own graph.
    "policy": ('doc           = "Core names a product object', [0, 1, 1, 1]),
}


@pytest.mark.parametrize("pushed", sorted(PUSHED))
def test_a_compare_after_a_missed_warm_reads_the_retarget_symbols_from_its_scans(
    repo: Path,  # noqa: F811 - the fixture
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pushed: str,
) -> None:
    """Retarget admission reads the core symbols of base code and head code under the base policy,
    which compare's scans have linked. A scan lets go of every graph before the next one links, and
    a core link costs about as much as a scan's, so the symbols must outlive the graphs."""
    # Its unknown rows name the target: renamed, they would be new unknowns and block the change.
    (repo / "scripts/new_tool.py").unlink()
    for path in repo.rglob("*.py"):
        text = path.read_text()
        if RENAMED.search(text):
            path.write_text(RENAMED.sub("widget_sum", text))
    edited, held = PUSHED[pushed]
    if edited:
        preset = (repo / PRESET).read_text()
        assert edited in preset
        (repo / PRESET).write_text(preset.replace(edited, edited.replace("Core names", "Core code names"), 1))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "ledger"))
    code, out, err = run_cli(repo, "check", "--write-ledger", "--record-growth")
    assert code == 0, out + err
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "rename")
    # No summary in the store, as after a missed warm.
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "push"))
    alive = graphs_alive_at_each_link(monkeypatch)
    cores = core_links(monkeypatch)
    code, out, err = run_cli(
        repo, "compare", "--base", "HEAD^1", "--head", "HEAD", "--base-engine", "current", "--json"
    )
    assert code == 0, out + err
    report = json.loads(out)
    targets = {row["key"][0] for row in report["sections"]["admitted_retargets"]["items"]}
    assert "products.legacy.backend.logic.widgets.widget_sum" in targets, out + err
    assert cores == []
    assert alive == held
