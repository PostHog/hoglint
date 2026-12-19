"""The version and lock probes used by the commit hook."""

from __future__ import annotations

import os
import sys
import subprocess
from pathlib import Path

import pytest

from hoglint.cli import Version

from rules.test_compare import RUNNING_VERSION, installed_engine


@pytest.mark.parametrize("wheel", [False, True])
def test_version_before_engine_import(tmp_path: Path, wheel: bool) -> None:
    root = installed_engine(tmp_path) if wheel else Path(__file__).resolve().parents[2]
    expected = f"hoglint {RUNNING_VERSION}" if wheel else Version.text()
    stale = tmp_path / "other" / "hoglint-9.9.dist-info"
    stale.mkdir(parents=True)
    (stale / "METADATA").write_text("Metadata-Version: 2.1\nName: hoglint\nVersion: 9.9\n")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(map(str, [stale.parent, root]))}
    code = "import sys, runpy; sys.modules['hoglint.cli'] = None; runpy.run_module('hoglint', run_name='__main__')"
    for args in (["-m", "hoglint"], ["-c", code]):
        done = subprocess.run(
            [sys.executable, *args, "--version"], env=env, cwd=tmp_path, capture_output=True, check=False
        )
        assert (done.returncode, done.stdout, done.stderr) == (0, (expected + "\n").encode(), b"")
