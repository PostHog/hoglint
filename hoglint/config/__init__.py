"""Policy config: load, merge, validate, explain."""

from __future__ import annotations

from pathlib import Path

from hoglint.config.loader import PACK_PREFIX, PACKS_DIR, ConfigError, ConfigLoader, MergedConfig
from hoglint.config.model import Config
from hoglint.config.schema import build_config
from hoglint.plugins import PACK_MODULE_PREFIX, import_plugins
from hoglint.project_python import ProjectLookup

CONFIG_FILE = "hoglint.toml"


def plugin_modules(merged: MergedConfig) -> list[str]:
    """Modules that register this config's plugins: the module of each extended pack."""
    return [
        PACK_MODULE_PREFIX + label.removeprefix(PACK_PREFIX) for label in merged.files if label.startswith(PACK_PREFIX)
    ]


def load_config(
    repo_root: Path, config_file: Path | None = None, packs_dir: Path = PACKS_DIR, historical: bool = False
) -> Config:
    """`historical` reads a base commit's config (`build_config`). Any other load gives the
    command's lookup of the project's Python its `[discovery] python`; a base commit's checkout
    holds no environment."""
    path = config_file if config_file is not None else repo_root / CONFIG_FILE
    merged = ConfigLoader(repo_root, packs_dir).load(path)
    problems = import_plugins(plugin_modules(merged))
    if problems:
        raise ConfigError(problems)
    config = build_config(merged, historical)
    if not historical:
        ProjectLookup.note_config(config.discovery.get("python"))
    return config


__all__ = [
    "CONFIG_FILE",
    "Config",
    "ConfigError",
    "ConfigLoader",
    "MergedConfig",
    "build_config",
    "load_config",
]
