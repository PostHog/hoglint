"""Hash constraints for the default base-engine install, from the base snapshot's uv lock."""

from __future__ import annotations

import re
import tomllib
from collections import defaultdict
from pathlib import Path
from typing import Any

from hoglint.ledger.errors import EngineError

type Package = dict[str, Any]


def normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def closure(packages: list[Package], engine: str) -> dict[str, list[Package]]:
    """Follow runtime dependencies and requested extras only. A second edge to a package
    may enable another extra, even when its ordinary dependencies have been visited."""
    index: dict[str, list[Package]] = defaultdict(list)
    for package in packages:
        index[normalized(str(package.get("name", "")))].append(package)
    reached: dict[str, list[Package]] = {}
    pending: list[Package] = [{"name": engine}]
    seen: set[tuple[str, str, str]] = set()
    while pending:
        edge = pending.pop()
        name = normalized(edge["name"])
        version = edge.get("version", "")
        matches = [p for p in index[name] if not version or p.get("version") == version]
        entries = reached.setdefault(name, [])
        extras = edge.get("extra", [])
        if not isinstance(extras, list) or not all(isinstance(extra, str) for extra in extras):
            raise EngineError(f"the base engine lock has an invalid extra for {name}")
        for extra in ("", *extras):
            key = name, version, extra
            if key in seen:
                continue
            seen.add(key)
            for package in matches:
                if package not in entries:
                    entries.append(package)
                if extra:
                    pending.extend(package.get("optional-dependencies", {}).get(extra, []))
                else:
                    pending.extend(package.get("dependencies", []))
    return reached


def hashes(package: Package) -> set[str]:
    files = [*package.get("wheels", []), package.get("sdist", {})]
    return {file["hash"] for file in files if "hash" in file}


def constraint(name: str, entries: list[Package]) -> str:
    if not entries or not all(hashes(entry) for entry in entries):
        raise EngineError(f"the base engine lock has no hash for {name}")
    if len(entries) != 1:
        raise EngineError(f"the base engine lock has multiple pins for {name}")
    version = entries[0].get("version", "")
    # Only literal pins and digests can enter the installer input, never requirement options.
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) or not re.fullmatch(
        r"[a-zA-Z0-9][a-zA-Z0-9.!+_-]*", version
    ):
        raise EngineError(f"the base engine lock has an invalid pin for {name}")
    allowed = sorted(hashes(entries[0]))
    if not all(re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest) for digest in allowed):
        raise EngineError(f"the base engine lock has an invalid hash for {name}")
    return f"{name}=={version}" + "".join(f" --hash={digest}" for digest in allowed) + "\n"


def constraints(packages: list[Package], engine: str) -> tuple[str, tuple[str, ...]]:
    """An empty result preserves the original install for an entirely unhashed pin.
    Constraints let the installer select the dependencies needed on this platform."""
    try:
        reached = closure(packages, engine)
        if not any(hashes(package) for entries in reached.values() for package in entries):
            return "", ()
        pins = "".join(constraint(name, reached[name]) for name in sorted(reached))
        # The closure visits the engine first. Ignore unrelated project indexes.
        registries: dict[str, None] = {}
        for name, (entry,) in reached.items():
            registry = entry.get("source", {}).get("registry", "")
            if not isinstance(registry, str):
                raise EngineError(f"the base engine lock has an invalid registry for {name}")
            if registry:
                registries[registry] = None
        return pins, tuple(registries)
    except (AttributeError, KeyError, TypeError) as error:
        raise EngineError(f"the base engine lock has invalid dependency or hash data: {error}") from error


def named_registries(root: Path, registries: tuple[str, ...]) -> tuple[str, ...]:
    """Recover uv credential names only for indexes already selected by the base lock."""
    if not registries:
        return ()
    config = root / "uv.toml"
    try:
        if config.is_file():
            settings = tomllib.loads(config.read_text(encoding="utf-8"))
        else:
            project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
            settings = project.get("tool", {}).get("uv", {})
        indexes = settings.get("index", [])
    except (OSError, ValueError, AttributeError):
        return registries
    if not isinstance(indexes, list):
        return registries
    names: dict[str, str] = {}
    for index in indexes:
        if not isinstance(index, dict):
            continue
        name, url = index.get("name"), index.get("url")
        if isinstance(url, str) and isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9._-]+", name):
            names.setdefault(url.rstrip("/"), name)
    return tuple(f"{name}={url}" if (name := names.get(url.rstrip("/"))) else url for url in registries)
