from __future__ import annotations

import pytest

from hoglint.core.config import PathGlobs
from hoglint.outputs.tach_map import TachResolver

TACH_EXCLUDES = ("**/*__pycache__", "**/*egg-info", "docs", "products/posthog_ai/eval_harness", "products/*/evals")


@pytest.mark.parametrize(
    ("path", "excluded"),
    [
        ("products/x/evals/run.py", True),
        ("products/x/backend/evals/run.py", False),
        ("products/posthog_ai/eval_harness/a/b.py", True),
        ("products/posthog_ai/eval_harness_v2.py", False),
        ("a/docs/conf.py", True),
        ("a/docs.py", False),
        ("a/x__pycache__/m.py", True),
    ],
)
def test_excludes_follow_gitignore_globs(path: str, excluded: bool) -> None:
    assert PathGlobs(TACH_EXCLUDES).matches(path) is excluded


@pytest.mark.parametrize("patterns", [(), TACH_EXCLUDES, ("*.pyi", "pkg/**/test_*.py", "a/b")])
def test_batched_excludes_match_individual_paths_in_order(patterns: tuple[str, ...]) -> None:
    globs = PathGlobs(patterns)
    paths = [
        "main.py",
        "main.pyi",
        "a/b/c.py",
        "a/b/deep/m.py",
        "a/b.py",
        "docs/a.py",
        "pkg/x/test_a.py",
        "pkg/x/keep.py",
        "a/docs/main.py",
        "pkg/x/stub.pyi",
        "products/x/evals/run.py",
        "pkg/x/keep.py",
        "/root.py",
        "a//b/c.py",
        "",
    ]
    assert globs.unmatched(paths) == [path for path in paths if not globs.matches(path)]


@pytest.mark.parametrize(
    ("dotted", "case_insensitive", "expected"),
    [
        ("pkg.mod", False, "pkg/mod.pyi"),
        ("pkg.mod.Thing", False, "pkg/mod.pyi"),
        ("pkg", False, "pkg/__init__.py"),
        ("pkg.Mod", False, "pkg/__init__.py"),
        ("pkg.Mod", True, "pkg/Mod.pyi"),
        ("pkg.mod.a.b", False, None),
    ],
)
def test_tach_resolution_order_and_member_fallback(dotted: str, case_insensitive: bool, expected: str | None) -> None:
    resolver = TachResolver(["pkg/__init__.py", "pkg/mod.py", "pkg/mod.pyi"], (".",), case_insensitive)
    assert resolver.resolve(dotted) == expected
