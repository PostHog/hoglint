"""A fresh command reuses syntax only. A changed input still reaches every reader."""

import os
import sys
import json
import tomllib
import subprocess
from pathlib import Path

import pytest

from hoglint.cli import RunMemo
from hoglint.ledger import parsed
from hoglint.ledger.cache import RunStores
from hoglint.ledger.file import LedgerFile, text_digest

from model_repo.recording import full_check_only
from model_repo.test_hook_lines import (
    BAD_IMPORT,
    INVENTORY_API,
    base as base,  # noqa: PLC0414
    hook,
    repo as repo,  # noqa: PLC0414
)
from model_repo.test_hook_output import git, write


@pytest.fixture(autouse=True)
def full_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests judge the full check's reuse of stored answers, never the quick check."""
    full_check_only(monkeypatch)


def test_digest_boundary(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOGLINT_PACK_MEMO", "off")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setattr(RunMemo, "lookup", lambda *args: None)
    output = tmp_path / "report.json"

    def run():
        git(repo, "add", "-A")
        result = hook(repo, "--json-out", str(output))
        assert result[0] in (0, 1, 2), result
        return result, output.read_bytes()

    write(repo, INVENTORY_API, BAD_IMPORT)
    first = run()
    with monkeypatch.context() as patch:
        patch.setattr(tomllib, "loads", lambda *args: pytest.fail("parsed identical policy"))
        patch.setattr(LedgerFile, "read_header", lambda *args: pytest.fail("parsed identical ledger"))
        assert run() == first
    root = repo / "hoglint.toml"
    original = root.read_text()
    root.write_text(original.replace("docs/**", "docs/*x"))
    write(repo, "docs/test.py", BAD_IMPORT)
    second = run()
    assert second != first
    for path in (tmp_path / "hoglint/answers/parsed").glob("*.json"):
        path.write_bytes(b"broken")
    assert run() == second
    monkeypatch.setenv("HOGLINT_NO_ANSWER_CACHE", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cold"))
    assert run() == second


@pytest.mark.parametrize("enabled", ["0", "1"])
def test_concurrent_warm(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: str) -> None:
    monkeypatch.setenv("HOGLINT_NO_ANSWER_CACHE", "" if enabled == "1" else "1")

    monkeypatch.setattr(RunMemo, "lookup", lambda *args: None)
    monkeypatch.setenv("HOGLINT_BASE_ENGINE", "current")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    assert hook(repo)[0] == 0
    write(repo, INVENTORY_API, BAD_IMPORT)
    git(repo, "add", "-A")
    warm = tmp_path / "warm"
    script = """from model_repo.harness import stub_site
from hoglint.cli import main
with stub_site():
    raise SystemExit(main())
"""
    with subprocess.Popen(
        [sys.executable, "-c", script, "--repo", str(repo), "warm-base", "--base", "HEAD", "--out", str(warm)],
        env=dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path)),
    ) as child:
        assert hook(repo)[0] == 1
        assert child.wait(timeout=45) == 0
    assert json.loads(warm.read_text())["outcome"] in ("stored", "warmed")
    path = tmp_path / "hoglint/changes/v1.sqlite"
    if enabled == "1":
        # Only a quick check's first run records a root: neither the full check nor a scan does.
        assert not path.exists()
    else:
        assert not path.parent.exists()
    assert hook(repo)[0] == 1


def test_syntax_types_and_damage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    with RunStores.of_environment().as_current():
        text = "date=2026-03-01\ntime=12:45:00\nstamp=2026-03-01T10:00:00Z\nfloat=inf\ntable=[{date='x'}]"
        raw = tomllib.loads(text)
        parsed.table(text).clear()
        assert parsed.table(text) == raw
        same = '{"x":1}'
        assert parsed.table(same, as_json=True) == {"x": 1}
        with pytest.raises(tomllib.TOMLDecodeError):
            parsed.table(same)
        conflict = "# schema=7\n<<<<<<< branch\nr\\tt\t1\nr\\tt\t2\n>>>>>>> main\n"
        assert LedgerFile.parse(conflict) == LedgerFile.from_source(conflict, text_digest(conflict))
        assert LedgerFile.parse(conflict).conflicted
