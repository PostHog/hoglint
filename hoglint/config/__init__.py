"""Policy config: load, merge, validate, explain."""

from __future__ import annotations

from pathlib import Path

from hoglint.config.loader import PACK_PREFIX, PACKS_DIR, ConfigError, ConfigLoader, MergedConfig
from hoglint.config.model import Config
from hoglint.config.schema import build_config
from hoglint.plugins import PACK_MODULE_PREFIX, import_plugins
from hoglint.project_python import ProjectPython

CONFIG_FILE = "hoglint.toml"


def plugin_modules(merged: MergedConfig) -> list[str]:
    """Modules that register this config's plugins: the module of each extended pack."""
    return [
        PACK_MODULE_PREFIX + label.removeprefix(PACK_PREFIX) for label in merged.files if label.startswith(PACK_PREFIX)
    ]


def load_config(
    repo_root: Path, config_file: Path | None = None, packs_dir: Path = PACKS_DIR, historical: bool = False
) -> Config:
    """`historical` reads a base commit's config (`build_config`)."""
    path = config_file if config_file is not None else repo_root / CONFIG_FILE
    merged = ConfigLoader(repo_root, packs_dir).load(path)
    problems = import_plugins(plugin_modules(merged))
    if problems:
        raise ConfigError(problems)
    return build_config(merged, historical)


def project_python(repo_root: Path) -> ProjectPython:
    """The project's Python of a run in `repo_root` (hoglint/project_python.py), with
    `[discovery] python` of the working tree's config as merged from the files it extends: the
    environment belongs to the working directory, whichever tree a command judges. Only that key
    is read here; a file that does not read is left to the load of the tree the command judges
    (`check --index` judges the index's, which may read)."""
    path = repo_root / CONFIG_FILE
    configured = None
    try:
        merged = ConfigLoader(repo_root, PACKS_DIR).load(path) if path.is_file() else None
    except ConfigError:
        merged = None
    if merged is not None:
        configured = merged.data.get("discovery", {}).get("python")
    if configured is not None and not isinstance(configured, str):
        raise ConfigError([f"discovery.python: must be a path to an interpreter, not {configured!r}"])
    try:
        return ProjectPython.of_repo(repo_root, configured)
    except FileNotFoundError as error:
        raise ConfigError([f"discovery.python: {error}"]) from error


__all__ = [
    "CONFIG_FILE",
    "Config",
    "ConfigError",
    "ConfigLoader",
    "MergedConfig",
    "build_config",
    "load_config",
    "project_python",
]
