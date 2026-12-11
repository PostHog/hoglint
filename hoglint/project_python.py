"""The project's Python: the interpreter whose environment the analyzed project runs in.

Hoglint may run in an environment of its own (`uvx --from hoglint==<pin>`), apart from the
project's virtual environment, as mypy (`python_executable`) and pyright (`venv`) do. What
describes the analyzed project (its third-party sources, its builtin names, the distributions a
provider imports) comes from the project's Python; what describes Hoglint's own code (its
answer keys, its imports) stays with the interpreter that runs it.

The project's Python is the first of:
- `PROJECT_PYTHON_ENV`, which this engine sets for the processes it starts: a base engine runs
  on a base checkout, a temp tree with no `.venv`, where a relative `[discovery] python` would
  name another file;
- `[discovery] python` in the config the command loads, relative to the repo root or absolute;
- `$VIRTUAL_ENV/bin/python`, then `<repo>/.venv/bin/python`, the first that exists;
- the interpreter Hoglint runs in.

`uvx` and `uv tool run` set no `VIRTUAL_ENV` of their own; they pass on the caller's.
"""

from __future__ import annotations

import os
import sys
import json
import builtins
import sysconfig
import subprocess
import importlib.util
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any, ClassVar

from hoglint.ledger.errors import ConfigError, EngineError

PROJECT_PYTHON_ENV = "HOGLINT_PROJECT_PYTHON"
CONFIG_KEY = "discovery.python"
VENV_CONFIG = "pyvenv.cfg"
RUNNING = "the interpreter hoglint runs in"
ASK_SECONDS = 60
# What the run needs from a Python that is not the running one, asked once.
QUERY = """
import builtins, json, sys, sysconfig
json.dump({
    "purelib": sysconfig.get_paths()["purelib"],
    "version_info": list(sys.version_info[:2]),
    "builtins": sorted(dir(builtins)),
    "path": sys.path,
}, sys.stdout)
"""
LOCATE = """
import importlib.util, json, sys
specs = {name: importlib.util.find_spec(name) for name in sys.argv[1:]}
json.dump({name: list(spec.submodule_search_locations or []) if spec else [] for name, spec in specs.items()}, sys.stdout)
"""


def environment_of(executable: Path) -> Path:
    """The environment an interpreter belongs to: its virtual environment, else the interpreter
    file itself. A venv's `bin/python` is often a link to the base interpreter, so two venvs of
    one base Python differ only by their directory."""
    venv = executable.absolute().parent.parent
    if (venv / VENV_CONFIG).is_file():
        return Path(os.path.realpath(venv))
    return Path(os.path.realpath(executable))


def configured_interpreter(repo: Path, configured: object) -> Path:
    """`[discovery] python`, checked: a non-empty string naming a file, relative to the repo root
    or absolute. Anything else is a config error: the run would read no third-party source, never
    an empty answer."""
    if not isinstance(configured, str) or not configured:
        raise ConfigError([f"{CONFIG_KEY}: must be a path to an interpreter, not {configured!r}"])
    executable = Path(os.path.abspath(repo / configured))
    if not executable.is_file():
        raise ConfigError([f"{CONFIG_KEY}: {configured} is no interpreter: {executable} does not exist"])
    return executable


@dataclass(frozen=True)
class Answer:
    """What a run reads from the project's Python."""

    purelib: Path
    version_info: tuple[int, int]
    builtins: tuple[str, ...]
    path: tuple[str, ...]


class ProjectPython:
    """One project's Python. When it is the interpreter Hoglint runs in, every answer comes from
    this process; otherwise it is asked once, in one subprocess, on first use, and the answer is
    kept."""

    def __init__(self, executable: Path, origin: str) -> None:
        self.executable = executable
        self.origin = origin
        self.own = environment_of(executable) == environment_of(Path(sys.executable))

    @staticmethod
    def of_running() -> ProjectPython:
        return ProjectPython(Path(sys.executable), RUNNING)

    @staticmethod
    def current() -> ProjectPython:
        """The project's Python of the running command; outside one, the interpreter Hoglint runs in."""
        if ProjectLookup.running is not None:
            return ProjectLookup.running.found
        return ProjectPython.of_running()

    def ask(self, script: str, *args: str) -> Any:
        """The JSON `script` prints when the project's Python runs it. `-I` keeps the caller's
        PYTHONPATH (a base engine's locators) out of the answer."""
        try:
            asked = subprocess.run(
                [str(self.executable), "-I", "-c", script, *args],
                capture_output=True,
                text=True,
                check=False,
                timeout=ASK_SECONDS,
            )
            if asked.returncode != 0:
                raise EngineError(f"exit {asked.returncode}: {asked.stderr.strip()[-2000:]}")
            return json.loads(asked.stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired, EngineError) as error:
            raise EngineError(f"{self.describe()} did not answer: {error}") from error

    @cached_property
    def answer(self) -> Answer:
        if self.own:
            return Answer(
                Path(sysconfig.get_paths()["purelib"]),
                (sys.version_info[0], sys.version_info[1]),
                tuple(sorted(dir(builtins))),
                tuple(sys.path),
            )
        data = self.ask(QUERY)
        major, minor = data["version_info"]
        return Answer(Path(data["purelib"]), (major, minor), tuple(data["builtins"]), tuple(data["path"]))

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

    def package_locations(self, packages: tuple[str, ...]) -> dict[str, list[str]]:
        """The directories the project's import system finds each package in, for editable
        installs, whose RECORD lists no source: all packages in one question."""
        if not packages:
            return {}
        if self.own:
            specs = {package: importlib.util.find_spec(package) for package in packages}
            return {name: list(spec.submodule_search_locations or []) if spec else [] for name, spec in specs.items()}
        return self.ask(LOCATE, *packages)

    def make_importable(self) -> None:
        """Lets this process import the project's distributions (a provider's `distributions`):
        the project's `sys.path` entries this process lacks go at the end of its own, so Hoglint's
        own dependencies keep precedence over the project's copies. Only a project Python of the
        same minor version: code built or written for another one may not import here."""
        if self.own:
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


class ProjectLookup:
    """The lookup of one command in `repo` (see the module doc). It runs on first use, so the
    command's own config load gives it `[discovery] python` (`configure`) and a command that
    reads no project never looks."""

    running: ClassVar[ProjectLookup | None] = None

    def __init__(self, repo: Path, environ: Mapping[str, str] | None = None) -> None:
        self.repo = repo
        self.environ = os.environ if environ is None else environ
        self.configured: object = None

    def configure(self, configured: object) -> None:
        """`[discovery] python` of the config the command loaded. A lookup that already ran
        without it would have found another interpreter, which is an engine error, never a run
        that reads the wrong environment."""
        if "found" in self.__dict__ and configured != self.configured and PROJECT_PYTHON_ENV not in self.environ:
            raise EngineError(f"the project's Python was looked up before the config named {CONFIG_KEY}")
        self.configured = configured

    @cached_property
    def found(self) -> ProjectPython:
        passed = self.environ.get(PROJECT_PYTHON_ENV)
        if passed:
            return ProjectPython(Path(passed), "the hoglint that started this one")
        if self.configured is not None:
            return ProjectPython(
                configured_interpreter(self.repo, self.configured), f"[discovery] python = {self.configured}"
            )
        candidates = [
            (self.environ.get("VIRTUAL_ENV", ""), "$VIRTUAL_ENV"),
            (str(self.repo / ".venv"), ".venv in the repo"),
        ]
        for value, origin in candidates:
            executable = Path(value) / "bin" / "python"
            if value and executable.is_file():
                return ProjectPython(executable, origin)
        return ProjectPython.of_running()

    @staticmethod
    def of_command(repo: Path) -> ProjectLookup:
        """The lookup a command in `repo` runs under: the running one when a command runs this
        one in its own process, else a new one."""
        return ProjectLookup.running or ProjectLookup(repo)

    @contextmanager
    def as_current(self) -> Iterator[ProjectLookup]:
        before = ProjectLookup.running
        ProjectLookup.running = self
        try:
            yield self
        finally:
            ProjectLookup.running = before

    @staticmethod
    def note_config(configured: object) -> None:
        """Gives the running lookup the value of the config the command loaded."""
        if ProjectLookup.running is not None:
            ProjectLookup.running.configure(configured)

    @staticmethod
    def child_env() -> dict[str, str]:
        """The variable that hands the project's Python to a process this command starts; none
        outside a command."""
        if ProjectLookup.running is None:
            return {}
        return {PROJECT_PYTHON_ENV: str(ProjectLookup.running.found.executable)}
