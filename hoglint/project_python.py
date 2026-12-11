"""The project's Python: the interpreter whose environment the analyzed project runs in.

Hoglint may run in an environment of its own (`uvx --from hoglint==<pin>`), apart from the
project's virtual environment, as mypy (`python_executable`) and pyright (`venv`) do. What
describes the analyzed project (its third-party sources, its builtin names, the distributions a
provider imports) comes from the project's Python; what describes Hoglint's own code (its
answer keys, its imports) stays with the interpreter that runs it.

The project's Python is the first of:
- `[discovery] python` in the repo's config, relative to the repo root or absolute;
- `$VIRTUAL_ENV`, then `$UV_PROJECT_ENVIRONMENT` (relative to the repo root), then `<repo>/.venv`,
  the first whose `bin/python` exists;
- the interpreter Hoglint runs in.

`uvx` and `uv tool run` set no `VIRTUAL_ENV` of their own; they pass on the caller's. `uv run
--with` sets it to an overlay of its own, whose `pyvenv.cfg` names the environment it extends:
that one is the project's, so a run never takes Hoglint's own layer for it.
"""

from __future__ import annotations

import os
import sys
import json
import builtins
import sysconfig
import subprocess
import importlib.util
import importlib.machinery
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import ClassVar

from hoglint.ledger.errors import EngineError

ENVIRONMENT_VARIABLES = ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT")
REPO_ENVIRONMENT = ".venv"
VENV_CONFIG = "pyvenv.cfg"
# The key uv writes into the pyvenv.cfg of an ephemeral `uv run --with` overlay.
OVERLAY_KEY = "extends-environment"
RUNNING = "the interpreter hoglint runs in"
QUERY_SECONDS = 60
# What the run needs from a Python that is not the running one, asked once. `-I` keeps the
# caller's PYTHONPATH (a base engine's locators) out of the answer.
QUERY = """
import builtins, json, sys, sysconfig
json.dump({
    "purelib": sysconfig.get_paths()["purelib"],
    "version": sys.version,
    "version_info": list(sys.version_info[:2]),
    "builtins": sorted(dir(builtins)),
    "path": sys.path,
}, sys.stdout)
"""
LOCATE = """
import importlib.util, json, sys
spec = importlib.util.find_spec(sys.argv[1])
json.dump(list(spec.submodule_search_locations or []) if spec else [], sys.stdout)
"""


def environment_of(executable: Path) -> Path:
    """The environment an interpreter belongs to: its virtual environment, else the interpreter
    file itself. A venv's `bin/python` is often a link to the base interpreter, so two venvs of
    one base Python differ only by their directory."""
    venv = executable.absolute().parent.parent
    if (venv / VENV_CONFIG).is_file():
        return Path(os.path.realpath(venv))
    return Path(os.path.realpath(executable))


def extended(environment: Path) -> Path:
    """The environment a uv overlay extends; any other environment as it is."""
    try:
        lines = (environment / VENV_CONFIG).read_text().splitlines()
    except OSError:
        return environment
    for line in lines:
        key, _, value = line.partition("=")
        if key.strip() == OVERLAY_KEY and value.strip():
            return Path(value.strip())
    return environment


@dataclass(frozen=True)
class Answer:
    """What a run reads from the project's Python."""

    purelib: Path
    version: str
    version_info: tuple[int, int]
    builtins: tuple[str, ...]
    path: tuple[str, ...]


class ProjectPython:
    """The project's Python of one run (see the module doc). When it is the interpreter Hoglint
    runs in, every answer comes from this process; otherwise it is asked once, in one subprocess,
    on first use, and the answer is kept for the run."""

    running: ClassVar[ProjectPython | None] = None

    def __init__(self, executable: Path, origin: str) -> None:
        self.executable = executable
        self.origin = origin
        self.own = environment_of(executable) == environment_of(Path(sys.executable))
        self.imported = False

    @staticmethod
    def of_running() -> ProjectPython:
        return ProjectPython(Path(sys.executable), RUNNING)

    @staticmethod
    def current() -> ProjectPython:
        """The project's Python of the running command; outside one, the interpreter Hoglint runs in."""
        if ProjectPython.running is not None:
            return ProjectPython.running
        return ProjectPython.of_running()

    @contextmanager
    def as_current(self) -> Iterator[ProjectPython]:
        before = ProjectPython.running
        ProjectPython.running = self
        try:
            yield self
        finally:
            ProjectPython.running = before

    @staticmethod
    def of_repo(repo: Path, configured: str | None, environ: Mapping[str, str] | None = None) -> ProjectPython:
        """The project's Python of a run in `repo`, given `[discovery] python` of its config. A
        configured interpreter that does not exist is a FileNotFoundError, which the config
        reports as its error: the run would read no third-party source, never an empty answer."""
        environ = os.environ if environ is None else environ
        if configured:
            executable = Path(os.path.abspath(repo / configured))
            if not executable.is_file():
                raise FileNotFoundError(f"{configured} is no interpreter: {executable} does not exist")
            return ProjectPython(executable, f"[discovery] python = {configured}")
        candidates = [(environ.get(name, ""), f"${name}") for name in ENVIRONMENT_VARIABLES]
        candidates.append((REPO_ENVIRONMENT, f"{REPO_ENVIRONMENT} in the repo"))
        for value, origin in candidates:
            if not value:
                continue
            environment = extended(Path(os.path.abspath(repo / value)))
            executable = environment / "bin" / "python"
            if executable.is_file():
                return ProjectPython(executable, origin)
        return ProjectPython.of_running()

    @cached_property
    def answer(self) -> Answer:
        if self.own:
            return Answer(
                Path(sysconfig.get_paths()["purelib"]),
                sys.version,
                (sys.version_info[0], sys.version_info[1]),
                tuple(sorted(dir(builtins))),
                tuple(sys.path),
            )
        try:
            asked = subprocess.run(
                [str(self.executable), "-I", "-c", QUERY],
                capture_output=True,
                text=True,
                check=False,
                timeout=QUERY_SECONDS,
            )
            if asked.returncode != 0:
                raise EngineError(f"exit {asked.returncode}: {asked.stderr.strip()[-2000:]}")
            data = json.loads(asked.stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired, EngineError) as error:
            raise EngineError(
                f"the project's Python {self.executable} ({self.origin}) did not answer: {error}"
            ) from error
        major, minor = data["version_info"]
        return Answer(
            Path(data["purelib"]), data["version"], (major, minor), tuple(data["builtins"]), tuple(data["path"])
        )

    @property
    def purelib(self) -> Path:
        return self.answer.purelib

    @property
    def builtins(self) -> tuple[str, ...]:
        return self.answer.builtins

    def describe(self) -> str:
        """The project's Python as a message names it."""
        if self.own:
            return f"the project's Python ({RUNNING}, {self.executable})"
        return f"the project's Python ({self.executable}, from {self.origin})"

    def package_locations(self, package: str) -> list[str]:
        """The directories the project's import system finds `package` in: for an editable install,
        whose RECORD lists no source. A path entry (a `.pth` line) is read from the project's
        `sys.path`; an install that only an import hook finds is asked of the project's Python."""
        if self.own:
            spec = importlib.util.find_spec(package)
            return list(spec.submodule_search_locations or []) if spec is not None else []
        spec = importlib.machinery.PathFinder.find_spec(package, list(self.answer.path))
        if spec is not None:
            return list(spec.submodule_search_locations or [])
        try:
            asked = subprocess.run(
                [str(self.executable), "-I", "-c", LOCATE, package],
                capture_output=True,
                text=True,
                check=True,
                timeout=QUERY_SECONDS,
            )
            return [str(location) for location in json.loads(asked.stdout)]
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            raise EngineError(f"{self.describe()} did not say where {package} is: {error}") from error

    def make_importable(self) -> None:
        """Lets this process import the project's distributions (a provider's `distributions`):
        the project's `sys.path` entries this process lacks go at the end of its own, so Hoglint's
        own dependencies keep precedence over the project's copies. Only a project Python of the
        same minor version: code built or written for another one may not import here."""
        if self.own or self.imported:
            return
        running = (sys.version_info[0], sys.version_info[1])
        if self.answer.version_info != running:
            found = ".".join(map(str, self.answer.version_info))
            here = ".".join(map(str, running))
            raise ImportError(
                f"{self.describe()} is Python {found}, hoglint runs under {here}: its packages do not import here"
            )
        sys.path.extend(entry for entry in self.answer.path if entry and entry not in sys.path)
        importlib.invalidate_caches()
        self.imported = True
