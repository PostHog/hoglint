"""Which source files exist in a snapshot, and which of them are analyzed."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from hoglint.core.config import CoreConfig
from hoglint.ledger.listing import SOURCE_SUFFIXES

SOURCE_PATTERNS = tuple(f"*{suffix}" for suffix in SOURCE_SUFFIXES)
# A hidden path: a directory or a file whose name starts with a dot, at any depth.
HIDDEN_PATTERNS = ("**/.*/**", "**/.*")


@dataclass(frozen=True)
class Inventory:
    """`files` all exist and resolve as modules; only `analyzed` files produce edges."""

    root: Path
    files: tuple[str, ...]
    analyzed: tuple[str, ...]


class Snapshot(Protocol):
    """The source files of one snapshot (`hoglint.native.snapshot.BlobSnapshot`)."""

    @property
    def root(self) -> Path: ...

    def source_paths(self, patterns: tuple[str, ...]) -> list[str]: ...


class Discovery:
    """Lists source files and splits them into analyzed files and resolvable-only files."""

    def __init__(self, config: CoreConfig) -> None:
        self.config = config

    def is_skipped(self, rel: str) -> bool:
        if self.config.include_hidden:
            return False
        return any(part.startswith(".") for part in rel.split("/"))

    def covers(self) -> list[str]:
        """The files `run` analyzes, as gitignore-style patterns read in order, the last match
        deciding: every source suffix at any depth, then each path it leaves out with a leading
        `!`. Hidden paths unless `include_hidden`; then everything under a directory named like a
        source file (`!**/*.py/**`), since in gitignore `**/*.py` matches such a directory and so
        every file under it. That also lists a source file under such a directory as not covered
        though `run` analyzes it, on purpose: a reader only widens what it selects. Then each
        exclude as `PathGlobs` reads it: without its outer slashes, so a pattern with no slash
        matches at any depth and one that matches a directory covers what is under it. `run` reads
        the whole snapshot, so no source root narrows the includes, and git lists no file inside a
        submodule. Never empty, includes first."""
        includes = [f"**/{pattern}" for pattern in SOURCE_PATTERNS]
        hidden = [] if self.config.include_hidden else list(HIDDEN_PATTERNS)
        named_like_source = [f"**/{pattern}/**" for pattern in SOURCE_PATTERNS]
        excludes = self.config.exclude_globs.normalized
        return [*includes, *(f"!{pattern}" for pattern in [*hidden, *named_like_source, *excludes])]

    def run(self, snapshot: Snapshot) -> Inventory:
        files = [rel for rel in snapshot.source_paths(SOURCE_PATTERNS) if not self.is_skipped(rel)]
        excludes = self.config.exclude_globs
        analyzed = [rel for rel in files if not excludes.matches(rel)]
        return Inventory(root=snapshot.root, files=tuple(files), analyzed=tuple(analyzed))
