"""A fast rejection must agree with the glob regex for all snapshot paths."""

from __future__ import annotations

import pytest

from hoglint.ledger.inputs import InputPatterns


@pytest.mark.parametrize(
    ("patterns", "path", "expected"),
    [
        (("**/*.py", "ledger"), "root.py", True),
        (("**/*.py", "ledger"), "other/ledger", False),
        (("**/*.py", "x/*/required/**"), "x/a/required/readme", True),
        (("**/*.py", "x/*/required/**"), "x/a/b/required/readme", False),
        (("**/*.py", "x/*/required/**"), "a\nb/c.py", True),
        (("x/*/required/a/**", "x/*/required/b/**"), "x/c/required/b/d", True),
        (("x/*/required/a/**", "x/*/required/b/**"), "x/c/required/c/d", False),
        (("root/**",), "else/root/file", False),
        (("root/**",), "root/\n", True),
        (("**/a?/**",), "ab/file", True),
        (("**/a?/**",), "a/b/file", False),
        (("x/**", "y/**"), "y/file", True),
        (("**", "x/**"), "other", True),
        (("**/",), "", True),
        (("",), "", True),
        ((), "", False),
    ],
)
def test_input_pattern_guards(patterns: tuple[str, ...], path: str, expected: bool) -> None:
    inputs = InputPatterns(patterns)
    assert inputs.matches(path) is expected
    assert inputs.matches(path) == (bool(patterns) and inputs.regex.fullmatch(path) is not None)
