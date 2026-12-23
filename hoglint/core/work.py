"""Run-local observations. The shell alone decides where to send them."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_current: ContextVar[dict[str, Any] | None] = ContextVar("work", default=None)


def zero_work() -> dict[str, Any]:
    return dict.fromkeys(("facts_loaded", "names_resolved", "pack_items_run", "edges_judged", "rows_built"), 0)


@contextmanager
def measure(*, collect: bool = True) -> Iterator[dict[str, Any]]:
    work = zero_work()
    if not collect:
        # Prediction and publication share this state, but no reader
        # needs the sets of opened files and per-step counters.
        yield work
        return
    token = _current.set(work)
    seen: set[int] = set()
    fields = _all_files.set(seen)
    try:
        yield work
    finally:
        _all_files.reset(fields)
        _current.reset(token)


def count(field: str, amount: int = 1) -> None:
    work = _current.get()
    if work is not None:
        work[field] = work.get(field, 0) + amount


# A caller can collect work for an in-process comparison. Checks never write diagnostics.
observations: ContextVar[list[dict[str, Any]] | None] = ContextVar("observations", default=None)


def record(tree: str, values: dict[str, Any]) -> None:
    sink = observations.get()
    if sink is not None:
        sink.append({"tree": tree, **values})


verifying: ContextVar[bool] = ContextVar("verifying", default=False)

_scopes: ContextVar[dict[str, int] | None] = ContextVar("step_scopes", default=None)


_loaded: ContextVar[set[int] | None] = ContextVar("loaded", default=None)


_all_files: ContextVar[set[int] | None] = ContextVar("pack_fields", default=None)


def load_field(file: int) -> None:
    seen = _all_files.get()
    if seen is not None and file not in seen:
        seen.add(file)
        count("consumer_facts")
    files = _loaded.get()
    if files is not None:
        files.add(file)


@contextmanager
def scope_step(name: str) -> Iterator[None]:
    """Record discovery even for an empty step or a failed constructor."""
    work = _current.get()
    if work is None:
        yield
        return
    row = {"before": 0, "total": 0, "items": 0}
    work.setdefault("scope_steps", {})[name] = row
    token = _scopes.set(row)
    files: set[int] = set()
    active = _loaded.set(files)
    try:
        yield
    finally:
        row["facts"] = len(files)
        _loaded.reset(active)
        _scopes.reset(token)


def visit_scopes(amount: int) -> None:
    row = _scopes.get()
    if row is not None:
        row["total"] += amount
        if not row["items"]:
            row["before"] += amount


def begin_item() -> None:
    row = _scopes.get()
    if row is not None:
        row["items"] += 1


def reused_items(n: int) -> None:
    row = _scopes.get()
    if row is not None:
        row["reused"] = row.get("reused", 0) + n


def pack_work(field: str, amount: int = 1) -> None:
    row = _scopes.get()
    if row is not None:
        row[field] = row.get(field, 0) + amount
