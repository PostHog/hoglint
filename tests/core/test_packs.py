"""Principle 4 of AGENTS.md: core holds no framework or company name.

Core is `hoglint/` outside `packs/` and the crate's `src/` outside `src/link/packs/`. Core imports
no pack, so a pack loads only when a config extends it (`extends = ["hoglint:<name>"]`), and core
names no framework or company, in code, comments, test data and shipped pages alike. The binding
crate (`binding/`) is left out: it holds each Rust pack's entry by design."""

from __future__ import annotations

import re
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOGLINT = ROOT / "hoglint"
PACKS = HOGLINT / "packs"
PACKS_MODULE = "hoglint.packs"
CRATE = ROOT / "src"
RUST_PACKS = CRATE / "link" / "packs"
# The text files core ships or builds from.
CORE_SUFFIXES = (".py", ".rs", ".md", ".toml")
# Framework and company names that belong in a pack or a preset. "facade" is PostHog's word for
# what the engine calls an export (D48).
FORBIDDEN_NAMES = re.compile(r"posthog|django|facade|celery|temporal", re.IGNORECASE)


class ImportedNames:
    """What the import statements of one source file name: each imported module, and each
    `module.name` of a from-import, with a relative import made absolute."""

    def __init__(self, path: Path) -> None:
        self.path = path
        # The package a relative import starts from: the directory, for a module and an `__init__.py` alike.
        self.package = path.relative_to(HOGLINT.parent).parent.parts

    def base(self, node: ast.ImportFrom) -> str:
        if not node.level:
            return node.module or ""
        anchor = self.package[: len(self.package) - node.level + 1]
        return ".".join([*anchor, node.module] if node.module else anchor)

    def names(self) -> list[str]:
        out: list[str] = []
        for node in ast.walk(ast.parse(self.path.read_bytes())):
            if isinstance(node, ast.Import):
                out.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                base = self.base(node)
                out.extend(f"{base}.{alias.name}" for alias in node.names)
        return out


def test_core_imports_no_pack() -> None:
    core = [path for path in sorted(HOGLINT.rglob("*.py")) if not path.is_relative_to(PACKS)]
    reaching = [
        f"{path.relative_to(HOGLINT.parent)}: {name}"
        for path in core
        for name in ImportedNames(path).names()
        if name == PACKS_MODULE or name.startswith(f"{PACKS_MODULE}.")
    ]
    assert core
    assert reaching == []


def core_files() -> list[Path]:
    python = [path for path in HOGLINT.rglob("*") if not path.is_relative_to(PACKS)]
    rust = [path for path in CRATE.rglob("*") if not path.is_relative_to(RUST_PACKS)]
    return sorted(path for path in python + rust if path.suffix in CORE_SUFFIXES)


def test_core_names_no_framework_or_company() -> None:
    core = core_files()
    naming = [
        f"{path.relative_to(ROOT)}:{number}: {line.strip()}"
        for path in core
        for number, line in enumerate(path.read_text().splitlines(), start=1)
        if FORBIDDEN_NAMES.search(line)
    ]
    assert core
    assert naming == [], "core names a framework or company; move it to a pack or a preset, or word it neutrally"


def test_core_crate_uses_no_rust_pack() -> None:
    packs = sorted(path.name for path in RUST_PACKS.iterdir() if path.is_dir())
    pack_path = re.compile(rf"packs::({'|'.join(packs)})\b")
    crate = [path for path in core_files() if path.suffix == ".rs"]
    reaching = [
        f"{path.relative_to(ROOT)}: {match.group(0)}"
        for path in crate
        for match in pack_path.finditer(path.read_text())
    ]
    assert packs
    assert crate
    assert reaching == []
