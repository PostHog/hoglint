"""Numbers the engine defines in Rust and Python reads from the binding, so they have one source:
the extractor's statement flags (src/facts.rs `flags`), the link's context bits (src/link/scope.rs
`ctx`, in `CONTEXT_NAMES` order) and where a call row holds its callee (binding/src/queries.rs).

Each is read on its first use, not at import: a run with a missing or stale native module still
stops at `bridge.load` with exit 3, and the rule classes import no native shell.
"""

from __future__ import annotations

from collections.abc import Iterable
from functools import cache
from types import ModuleType

from hoglint.model import Context


def native() -> ModuleType:
    from hoglint.native.bridge import import_module  # noqa: PLC0415 — the rule classes import no native shell

    return import_module()


@cache
def statement_flags() -> dict[str, int]:
    """The statement flags by their Rust names: `TYPE_ONLY`, `TC_ELSE`, `FUNC`, `CLASS`, `TRY`,
    `IF`, `BLOCK`."""
    return dict(native().STATEMENT_FLAGS)


@cache
def module_level_flags() -> int:
    """The blocks a module-level statement may sit in: if, try, with, loop and `TYPE_CHECKING` bodies."""
    flags = statement_flags()
    return flags["TYPE_ONLY"] | flags["TC_ELSE"] | flags["IF"] | flags["TRY"] | flags["BLOCK"]


@cache
def context_order() -> tuple[Context, ...]:
    """The contexts in the link's bit order: bit i is context i."""
    return tuple(Context(name) for name in native().CONTEXT_NAMES)


def context_bits(contexts: Iterable[str]) -> int:
    """Contexts, or their names, as the link's bits."""
    order = context_order()
    return sum(1 << order.index(Context(context)) for context in contexts)


@cache
def context_sets() -> tuple[frozenset[Context], ...]:
    """The contexts of each bit mask, by mask."""
    order = context_order()
    return tuple(
        frozenset(context for bit, context in enumerate(order) if mask & (1 << bit)) for mask in range(1 << len(order))
    )


@cache
def callee_fields() -> dict[str, int]:
    """Where each call kind's rows (`calls`, `callees`) hold the callee."""
    return dict(native().CALLEE_FIELDS)
