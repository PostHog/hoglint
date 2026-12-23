"""Every staged hook check as a quick check's first run, the only check that records its link."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest

from hoglint.core.work import observations, verifying
from hoglint.focused.check import FocusedCheck
from hoglint.focused.index import FocusedIndex
from hoglint.native.analysis import NativeAnalysis


def record_every_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Makes every `check --index --lines` a quick check's first run: the only check that records
    its link, publishes a change-store root and keeps the staged pack subscriptions. The tests of
    the change core's reuse read what the previous check recorded."""
    monkeypatch.setattr(FocusedCheck, "missing", lambda self, key, meta: "every check records")
    monkeypatch.setattr(FocusedIndex, "recent_failure", lambda self, key: "")


@pytest.fixture(autouse=True)
def compare_rules(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every check records its link, links from a stored root where one is within reach, and
    checks each reuse against a fresh evaluation; the change core's observations collect in a
    fresh list (`latest`). It runs for every test of a module that imports it."""
    record_every_check(monkeypatch)
    monkeypatch.setattr(NativeAnalysis, "PARTIAL", True)
    logs = observations.set([])
    oracle = verifying.set(True)
    try:
        yield
    finally:
        verifying.reset(oracle)
        observations.reset(logs)


def latest() -> dict[str, Any]:
    """The change core's last observation in this test."""
    logs = observations.get()
    assert logs
    return logs[-1]


def full_check_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Makes every `check --index --lines` the full check with the stores on, as a quick check's
    hand-off runs it: for the tests of the full check's own reuse of stored answers."""
    monkeypatch.setattr(FocusedCheck, "run", lambda self: self.check_tree(self.view))


def drop_focus(data: Any) -> Any:
    """A JSON report's object without `lines.focus`, which names the mode the hook's check took:
    a first run and the full check with the stores off print the same report besides it."""
    lines = data.get("lines") if isinstance(data, dict) else None
    if isinstance(lines, dict):
        lines.pop("focus", None)
    return data


def without_focus(raw: bytes) -> bytes:
    """`drop_focus` of a report's JSON text."""
    return json.dumps(drop_focus(json.loads(raw)), sort_keys=True, indent=2).encode()
