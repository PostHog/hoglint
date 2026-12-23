"""Helpers over dotted module names. The module index and the naming of paths live in the
link (src/link/paths.rs); packs read them through `hoglint.native.build.TracedModuleIndex`."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from hoglint.model import Resolution


def ancestors(module: str) -> list[str]:
    """`a.b.c` -> `a`, `a.b`: the packages `module` sits in, outermost first."""
    return [module[:i] for i, c in enumerate(module) if c == "."]


def longest_prefix(dotted: str, exists: Callable[[str], bool]) -> str | None:
    """The longest dotted prefix of `dotted` (itself included) that `exists` accepts."""
    parts = dotted.split(".")
    for end in range(len(parts), 0, -1):
        candidate = ".".join(parts[:end])
        if exists(candidate):
            return candidate
    return None


class FirstParty:
    """Top-level module names that are the repo's own code."""

    def __init__(self, roots: Iterable[str]) -> None:
        self.roots = frozenset(roots)

    def contains(self, module: str) -> bool:
        return module.partition(".")[0] in self.roots

    def resolution(self, module: str) -> Resolution:
        """A found target: resolved when it is first-party code, external otherwise."""
        return Resolution.RESOLVED if self.contains(module) else Resolution.EXTERNAL


def normalize_root(root: str) -> str:
    """A source root as a path prefix without slashes; the repo root is ""."""
    stripped = root.strip("/")
    return "" if stripped in ("", ".") else stripped
