"""Version lookup shared by the launcher and the engine."""

from __future__ import annotations

from pathlib import Path

DISTRIBUTION = "hoglint"
ENGINE_SOURCES = "engine-sources.txt"
PACKAGE_DIR = Path(__file__).resolve().parent


def crate_of(package_dir: Path) -> Path | None:
    crate = package_dir.parent
    return crate if (crate / ENGINE_SOURCES).is_file() else None


def running() -> str | None:
    """Only the running package's own directory counts, even with another install on sys.path."""
    from importlib.metadata import distributions  # noqa: PLC0415 - only installed engines need metadata

    for found in distributions(name=DISTRIBUTION, path=[str(PACKAGE_DIR.parent)]):
        if found.metadata["Name"] == DISTRIBUTION:
            return found.version
    return None


def number() -> str:
    crate = crate_of(PACKAGE_DIR)
    if crate is None:
        return running() or "unknown"
    import tomllib  # noqa: PLC0415 - only checkouts read the project file

    return str(tomllib.loads((crate / "pyproject.toml").read_text())["project"]["version"])


def text() -> str:
    crate = crate_of(PACKAGE_DIR)
    suffix = f" (checkout {crate})" if crate is not None else ""
    return f"{DISTRIBUTION} {number()}{suffix}"
