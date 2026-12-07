"""The glob translator Python keeps: the capture dialect of coverage globs and providers, and
the literal ends the ledger's inputs read. Label globs are matched in Rust (D168)."""

from __future__ import annotations

import time

import pytest

from hoglint.adapters.globs import GlobsAdapter
from hoglint.adapters.provenance import ProvenanceFile
from hoglint.globs import Braces, compile_glob, literal_ends


def captures(pattern: str, path: str) -> dict[str, str] | None:
    match = compile_glob(pattern).match(path)
    if match is None:
        return None
    return {key: value for key, value in match.groupdict().items() if value is not None}


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        # a capture name used twice must match the same segment both times
        ("products/{p}/backend/{p}.py", "products/billing/backend/billing.py", {"p": "billing"}),
        ("products/{p}/backend/{p}.py", "products/billing/backend/alerts.py", None),
        ("{a}/{a}", "same/same", {"a": "same"}),
        ("{a}/{a}", "same/other", None),
        # `**/` may match nothing
        ("**/b.py", "b.py", {}),
        ("a/**/b.py", "a/b.py", {}),
        # `*` and `?` stay inside one segment
        ("x?y/*.py", "xzy/f.py", {}),
        ("x?y/*.py", "x/y/f.py", None),
        ("posthog/redis.py", "posthog/redis.pyc", None),
    ],
)
def test_capture_globs_match_whole_paths(pattern: str, path: str, expected: dict[str, str] | None) -> None:
    assert captures(pattern, path) == expected


@pytest.mark.parametrize(
    ("pattern", "ends"),
    [
        ("products/{product}/**", ("products/", "")),
        ("**/tests/**", ("", "")),
        ("backend/logic.py", ("backend/logic.py", "backend/logic.py")),
        ("a/**/b.py", ("a/", "b.py")),
    ],
)
def test_literal_ends(pattern: str, ends: tuple[str, str]) -> None:
    assert literal_ends(pattern, Braces.CAPTURE) == ends


DEEP_PATHS = ["/".join(f"d{depth}" for depth in range(40)) + f"/x{index}.py" for index in range(1000)]


def test_adapter_globs_turn_deep_paths_away_by_their_literal_ends() -> None:
    # Unguarded, the regex of four `**/` takes seconds over these paths.
    pattern = "**/**/**/**/generated.py"
    provenance = ProvenanceFile([{"producer": "codegen", "outputs": [pattern]}])
    adapter = GlobsAdapter()
    start = time.process_time()
    for path in DEEP_PATHS:
        assert provenance.producers(path) == frozenset()
        assert adapter.covered(((pattern,), ()), path) == (False, "inputs.paths")
    assert time.process_time() - start < 0.25
    assert provenance.producers("a/b/generated.py") == frozenset({"codegen"})
