"""Only a quick check's first run asks the native link to record its answers."""

from __future__ import annotations

import json
import builtins
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hoglint.native.analysis import NativeAnalysis
from native.require import native_module

from model_repo.test_hook_lines import base, repo  # noqa: F401
from model_repo.test_hook_output import ONE_FINDING, git, write
from model_repo.test_json_output import run_cli


def test_recording_by_command(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    native = native_module()
    link = native.link_blobs
    analyze = NativeAnalysis.run
    trees = []
    recording = []
    imports = []
    load = builtins.__import__

    def observe(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "hoglint.native.changes":
            imports.append(name)
        return load(name, *args, **kwargs)

    def track(self: NativeAnalysis) -> Any:
        trees.append(self.options.tree)
        if self.options.tree:
            return analyze(self)
        with monkeypatch.context() as plain:
            plain.setattr(builtins, "__import__", observe)
            return analyze(self)

    def capture(*args: Any, **kwargs: Any) -> Any:
        recording.append(json.loads(args[4])["record"])
        return link(*args, **kwargs)

    def tree(rev: str) -> str:
        return subprocess.check_output(["git", "-C", repo, "rev-parse", rev + "^{tree}"], text=True).strip()

    def run(name: str, *args: str) -> list[bool]:
        cache = tmp_path / name
        monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
        trees.clear()
        recording.clear()
        code, out, err = run_cli(repo, *args)
        assert code in (0, 1), (out, err)
        assert (cache / "hoglint/changes").exists() == any(recording)
        if not any(recording):
            # A full check still writes standard summaries. No staged indexes are needed.
            for path in (cache / "hoglint/summaries").glob("*/*/*.json"):
                sections = json.loads(path.read_bytes())["sections"]
                assert not sections.keys() & {"projection", "line_scope", "declarations"}
        assert recording
        return recording.copy()

    monkeypatch.setattr(NativeAnalysis, "run", track)
    monkeypatch.setattr(native, "link_blobs", capture)
    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "change")
    assert not any(run("compare", "compare", "--base", "HEAD^1", "--json"))
    assert trees[:2] == [tree("HEAD"), tree("HEAD^1")]
    assert len(recording) == len(trees)
    assert run("scan", "scan", "--code-root", str(repo), "--out", str(tmp_path / "summary")) == [False]
    assert not any(run("plain", "check"))
    assert not any(run("index", "check", "--index"))
    # The hook's check with no index is a first run, the only check that records its link.
    staged = run("first-run", "check", "--index", "--lines")
    assert staged.count(True) == 1, (trees, staged)
    assert not imports
    monkeypatch.setenv("HOGLINT_NO_ANSWER_CACHE", "1")
    assert not any(run("disposable", "check", "--index", "--lines"))
