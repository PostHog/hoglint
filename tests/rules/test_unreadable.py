"""A source the engine has no facts of is a `source:unreadable` unknown, whatever the reason: a file
the parser rejects, one that does not decode, one too deep to walk, one the shell cannot read.
Unknown is never clean: the run exits 2, the hook blocks a commit that stages such a file, and
`[discovery] exclude` is how a repo keeps a deliberately broken file out."""

from __future__ import annotations

import sys
import json
import subprocess
from pathlib import Path

import pytest

from hoglint.facts import find_binary

from rules.test_compare import FILES, git_in, hoglint, needs_extractor, write_files

READER = "products/alerts/logic.py"
IMPORT = b"from products.billing.logic import charge\n"
BROKEN = {
    "syntax_error": (IMPORT + b"def broken(:\n    pass\n", "line 2, column 12: "),
    "decode_error": (IMPORT + b"NAME = '\xe9'\n", "line 2: byte 0xe9 is not UTF-8"),
}


def committed(repo: Path, body: bytes) -> None:
    write_files(repo, FILES)
    (repo / READER).write_bytes(body)
    git_in(repo, "init", "-q")
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")


@needs_extractor
@pytest.mark.parametrize("status", sorted(BROKEN))
def test_a_file_that_does_not_parse_makes_the_run_incomplete(status: str, tmp_path: Path) -> None:
    body, words = BROKEN[status]
    repo = tmp_path / "repo"
    committed(repo, body)
    run = hoglint(repo, "check", "--all")
    assert run.returncode == 2, run.stdout + run.stderr
    reason = f"{READER} could not be parsed ({status}, {words}"
    assert f"  source:unreadable [extractor, unreadable] {reason}" in run.stdout
    # The hook judges the commit's own lines: a broken file the commit does not touch is CI's.
    hook = hoglint(repo, "check", "--index", "--lines")
    assert hook.returncode == 0, hook.stdout
    assert "1 problem outside your staged lines will fail CI" in hook.stdout


@needs_extractor
def test_the_hook_blocks_a_staged_file_that_does_not_parse(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    committed(repo, IMPORT)
    (repo / "products/alerts/views.py").write_bytes(IMPORT + b"x = (\n")
    git_in(repo, "add", "products/alerts/views.py")
    hook = hoglint(repo, "check", "--index", "--lines")
    assert hook.returncode == 2, hook.stdout + hook.stderr
    assert "source:unreadable: this place has no facts, because hoglint cannot read the file." in hook.stdout
    assert "products/alerts/views.py could not be parsed (syntax_error, line 3, column 1: " in hook.stdout


@needs_extractor
def test_the_hook_blocks_a_staged_file_too_deep_to_walk(tmp_path: Path) -> None:
    """Finding 6c of the Dec 8 review: 20,000 attribute steps, which CPython compiles, overflowed
    the stack and killed the hook with a signal and no output, and the commit went through."""
    repo = tmp_path / "repo"
    committed(repo, IMPORT)
    (repo / "products/alerts/views.py").write_bytes(b"x = app" + b".b" * 20_000 + b"\n")
    git_in(repo, "add", "products/alerts/views.py")
    hook = hoglint(repo, "check", "--index", "--lines")
    assert hook.returncode == 2, hook.stdout + hook.stderr
    reason = "products/alerts/views.py nests too deep to walk (line 1: nests deeper than 1000 levels)"
    assert reason in hook.stdout


@needs_extractor
@pytest.mark.skipif(sys.platform != "linux", reason="ulimit -v bounds the address space on Linux only")
def test_a_deep_file_with_a_long_comment_is_unreadable_under_an_address_space_limit(tmp_path: Path) -> None:
    """Round 1 of PR #40: the stack to drop a too-deep tree was sized by the file's bytes, so a 4 MiB
    comment asked for a stack over 2 GiB; under a 1 GiB address space the extractor panicked and
    exited 101 with no record. Comments add bytes but no depth."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "deep.py").write_bytes(b"x = a" + b".b" * 1_100 + b"\n#" + b"c" * (4 << 20) + b"\n")
    limited = 'ulimit -v 1048576 && exec "$0" "$@"'
    run = subprocess.run(
        ["sh", "-c", limited, str(find_binary()), str(repo), "-", "--jobs", "1"],
        input="deep.py\n",
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode in (0, 2), run.stderr
    record = json.loads(run.stdout)
    assert (record["status"], record["error"]) == ("too_deep", "line 1: nests deeper than 1000 levels")


@needs_extractor
def test_a_file_in_the_encoding_its_cookie_names_is_read(tmp_path: Path) -> None:
    """A latin-1 file with a non-UTF-8 byte is valid Python: its import is a finding, not an unknown."""
    repo = tmp_path / "repo"
    committed(repo, b"# -*- coding: latin-1 -*-\n" + IMPORT + b"NAME = '\xe9'\n")
    run = hoglint(repo, "check", "--all")
    assert run.returncode == 1, run.stdout + run.stderr
    assert "products.alerts.logic names products.billing.logic.charge" in run.stdout
    assert "unreadable" not in run.stdout


@needs_extractor
def test_a_lazy_import_is_an_import(tmp_path: Path) -> None:
    """PEP 810 (Python 3.15): the module runs at the name's first use, so the edge is a runtime one."""
    repo = tmp_path / "repo"
    committed(repo, b"lazy " + IMPORT)
    run = hoglint(repo, "check", "--all")
    assert run.returncode == 1, run.stdout + run.stderr
    assert "products.alerts.logic names products.billing.logic.charge" in run.stdout


@needs_extractor
def test_discovery_exclude_keeps_a_broken_file_out(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    committed(repo, BROKEN["syntax_error"][0])
    config = (repo / "hoglint.toml").read_text()
    (repo / "hoglint.toml").write_text(config.replace("[discovery]\n", f'[discovery]\nexclude = ["{READER}"]\n', 1))
    run = hoglint(repo, "check", "--all")
    assert run.returncode == 0, run.stdout + run.stderr
    assert "unreadable" not in run.stdout
