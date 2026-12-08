"""`tests/rules/glob_dialect.txt`: hoglint/globs.py answers every row of the capture glob dialect
as the table says. The tests of src/link/rules/glob.rs read the same table, so the label globs
(Rust) and the coverage globs (Python) are one dialect."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from hoglint.globs import compile_glob, glob_matches

TABLE = Path(__file__).parent / "glob_dialect.txt"


def unescape(text: str) -> str:
    return "" if text == "''" else text.replace("\\n", "\n")


def rows() -> list[tuple[str, str, str]]:
    out = []
    for line in TABLE.read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        pattern, path, answer = line.split()
        out.append((pattern, unescape(path), unescape(answer)))
    return out


def answer_of(pattern: str, path: str) -> str:
    try:
        regex = compile_glob(pattern)
    except (re.error, ValueError):
        return "error"
    found = regex.match(path)
    assert glob_matches(pattern, path) == (found is not None)
    if found is None:
        return "-"
    return ",".join(f"{name}={text}" for name, text in found.groupdict().items()) or "match"


@pytest.mark.parametrize(("pattern", "path", "answer"), rows())
def test_the_python_globs_answer_the_dialect_table(pattern: str, path: str, answer: str) -> None:
    assert answer_of(pattern, path) == answer


def test_the_table_holds_the_cases_that_matter() -> None:
    answers = [answer for _, _, answer in rows()]
    assert len(answers) > 40
    assert {"-", "match", "error"} <= set(answers)
    assert any("," in answer and "=" in answer for answer in answers)
