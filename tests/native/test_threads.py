"""How many threads a run takes (D6)."""

from __future__ import annotations

from pathlib import Path

import pytest

from hoglint.core.analysis import AnalysisOptions
from hoglint.core.config import CoreConfig
from hoglint.native.analysis import NativeAnalysis


@pytest.mark.parametrize(
    ("staged", "override", "threads"),
    [
        (True, "", 4),  # pre-commit, and the baseline it starts
        (False, "", 0),  # every core
        (True, "3", 3),
    ],
)
def test_a_staged_run_takes_four_threads_unless_told_otherwise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, staged: bool, override: str, threads: int
) -> None:
    monkeypatch.setenv("HOGLINT_THREADS", override)
    options = AnalysisOptions(repo=tmp_path, config=CoreConfig(), work_dir=tmp_path, staged=staged)
    analysis = NativeAnalysis(options)
    assert analysis.threads() == threads
