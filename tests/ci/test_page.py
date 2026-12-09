"""`hoglint help ci`: the page ships in the package and names every `hoglint ci` command."""

from __future__ import annotations

import pytest

from hoglint.cli import main


def test_help_ci_prints_the_page_with_every_ci_command(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["help", "ci"]) == 0
    page = capsys.readouterr().out
    assert page.startswith("# hoglint in CI\n")
    for command in ("hoglint ci report <json file>", "hoglint ci facts stage <dir>", "hoglint ci facts install"):
        assert command in page
