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
- `$VIRTUAL_ENV/bin/python` when `VIRTUAL_ENV` is set, made absolute from the working directory;
  when it is the repo's `.venv`, the refusal below applies and is an EngineError;
- `<repo>/.venv/bin/python` when `<repo>/.venv` is a venv (it has `pyvenv.cfg` or `bin/python`)
  that git does not track and that is no link into the repo's own tree;
- the interpreter Hoglint runs in.

A set `VIRTUAL_ENV`, or a `<repo>/.venv` with `pyvenv.cfg`, whose interpreter is missing or a
dangling link is an EngineError: the run never falls through to another environment unseen.
A `<repo>/.venv` that git tracks in any form, or that links into the repo's tree, is never run: a
clone would run what the tree holds. The run
falls back to the interpreter Hoglint runs in, and `describe` says why. `[discovery] python` is
trusted as `[engine] install` and plugin modules are: the config names it on purpose.

`uvx` and `uv tool run` set no `VIRTUAL_ENV` of their own; they pass on the caller's.
"""

from __future__ import annotations

import os
import sys
import json
import hashlib
import builtins
import tempfile
import sysconfig
import subprocess
import importlib.util
import importlib.machinery
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any, ClassVar

from hoglint.ledger.errors import ConfigError, EngineError
from hoglint.ledger.listing import WorktreeStatus

PROJECT_PYTHON_ENV = "HOGLINT_PROJECT_PYTHON"
CONFIG_KEY = "discovery.python"
VENV_CONFIG = "pyvenv.cfg"
VENV_DIR = ".venv"
RUNNING = "the interpreter hoglint runs in"
ASK_SECONDS = 10
# What the run needs from a Python that is not the running one, asked once. Each script writes
# its JSON to the file its first argument names, never to stdout, where a banner or a `.pth`
# that prints would land.
QUERY = """
import builtins, json, sys, sysconfig
with open(sys.argv[1], "w") as out:
    json.dump({
        "purelib": sysconfig.get_paths()["purelib"],
        "version_info": list(sys.version_info[:2]),
        "builtins": sorted(dir(builtins)),
        "path": sys.path,
    }, out)
"""
LOCATE = """
import importlib.util, json, sys
specs = {name: importlib.util.find_spec(name) for name in sys.argv[2:]}
with open(sys.argv[1], "w") as out:
    json.dump({name: list(spec.submodule_search_locations or []) if spec else [] for name, spec in specs.items()}, out)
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

    def __init__(self, executable: Path, origin: str, refused: str = "") -> None:
        self.executable = executable
        self.origin = origin
        # Why the lookup passed over the repo's own environment, for the messages that name this one.
        self.refused = refused
        self.own = environment_of(executable) == environment_of(Path(sys.executable))

    @staticmethod
    def of_running(refused: str = "") -> ProjectPython:
        return ProjectPython(Path(sys.executable), RUNNING, refused)

    @staticmethod
    def current() -> ProjectPython:
        """The project's Python of the running command; outside one, the interpreter Hoglint runs in."""
        if ProjectLookup.running is not None:
            return ProjectLookup.running.found
        return ProjectPython.of_running()

    def ask(self, script: str, *args: str) -> Any:
        """The JSON `script` writes to the file named by its first argument when the project's
        Python runs it. `-I` keeps the caller's PYTHONPATH (a base engine's locators) out of the
        answer."""
        with tempfile.TemporaryDirectory(prefix="hoglint-ask-") as scratch:
            answer = Path(scratch) / "answer.json"
            try:
                asked = subprocess.run(
                    [str(self.executable), "-I", "-c", script, str(answer), *args],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=ASK_SECONDS,
                )
                if asked.returncode != 0:
                    raise EngineError(f"exit {asked.returncode}: {asked.stderr.strip()[-2000:]}")
                return json.loads(answer.read_text())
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

    def builtins_digest(self) -> str:
        """The builtin names as a stored summary records them: a summary of another project's
        Python may have read a name as a builtin that this one does not hold."""
        return hashlib.sha256("\0".join(self.builtins).encode()).hexdigest()[:16]

    def version(self) -> str:
        return ".".join(map(str, self.answer.version_info))

    def describe(self) -> str:
        """The project's Python as a message names it."""
        named = f"{RUNNING}, {self.executable}" if self.own else f"{self.executable}, from {self.origin}"
        refused = f"; {self.refused}" if self.refused else ""
        return f"the project's Python ({named}{refused})"

    def package_locations(self, packages: tuple[str, ...]) -> dict[str, list[str]]:
        """The directories the project's import system finds each package in, for editable
        installs, whose RECORD lists no source: all packages in one question."""
        if not packages:
            return {}
        if self.own:
            specs = {package: importlib.util.find_spec(package) for package in packages}
            return {name: list(spec.submodule_search_locations or []) if spec else [] for name, spec in specs.items()}
        return self.ask(LOCATE, *packages)

    def import_project_copy(self, name: str, locations: list[str]) -> None:
        """Imports the top-level package `name` from where the project's own import system finds
        it (`locations`, from `package_locations`), so an editable install through a meta-path
        finder (PEP 660, a `.pth` that runs code) is found too; else from the project's path. Its
        submodules follow from there. One already imported from elsewhere is an ImportError."""
        search = [str(Path(location).parent) for location in locations]
        spec = importlib.machinery.PathFinder.find_spec(name, search or [entry for entry in self.answer.path if entry])
        if spec is None or spec.loader is None:
            return  # not in the project's environment: the plugin's own check says so
        imported = sys.modules.get(name)
        if imported is not None:
            imported_spec = getattr(imported, "__spec__", None)
            if imported_spec is None or imported_spec.origin != spec.origin:
                raise ImportError(f"{name} is already imported from outside {self.describe()}")
            return
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(name, None)
            raise

    def make_importable(self, distributions: tuple[str, ...]) -> None:
        """Lets this process import the project's distributions (a provider's `distributions`):
        the project's `sys.path` entries this process lacks go at the end of its own, so Hoglint's
        own dependencies keep precedence over the project's copies. Each declared distribution is
        imported from the project's path, never from Hoglint's own, so the copy that runs is the
        one the summary key hashes (`Framework.digest`). Only a project Python of the same minor
        version: code built or written for another one may not import here."""
        if self.own:
            return
        running = (sys.version_info[0], sys.version_info[1])
        if self.answer.version_info != running:
            here = ".".join(map(str, running))
            raise ImportError(
                f"{self.describe()} is Python {self.version()}, hoglint runs under {here}: its packages do not import here"
            )
        sys.path.extend(entry for entry in self.answer.path if entry and entry not in sys.path)
        importlib.invalidate_caches()
        locations = self.package_locations(distributions)
        for name in distributions:
            self.import_project_copy(name, locations[name])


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

    @staticmethod
    def interpreter_of(venv: Path, why: str) -> Path:
        """`bin/python` of an environment the lookup takes; a missing one or a dangling link is an
        EngineError, never a run that reads another environment."""
        executable = venv / "bin" / "python"
        if not executable.is_file():
            raise EngineError(
                f"{why}, but its interpreter {executable} is missing or a dangling link; "
                "recreate the environment, or name the project's Python in [discovery] python"
            )
        return executable

    def refusal(self, venv: Path) -> str:
        """Why the repo's `venv` must not run, or "" when it may: git tracks it in any form (the
        entry itself, as a link, a file or a submodule, or a path under it; from the working
        tree's listing that the run reads too, one `git status` per process), or it is a link that leads into
        the repo's own tree. Either way a clone would supply the interpreter. A link to an
        environment outside the repo is the developer's own."""
        status = WorktreeStatus.of(self.repo)
        untracked = {entry.path for entry in status.entries if entry.untracked}
        name = venv.relative_to(self.repo).as_posix()
        listed = [*status.listing.modes, *status.listing.gitlinks]
        if any((path == name or path.startswith(f"{name}/")) and path not in untracked for path in listed):
            return f"{venv} is tracked by git, so hoglint does not run it"
        resolved = Path(os.path.realpath(venv))
        repo = Path(os.path.realpath(self.repo))
        if resolved != repo / name and resolved.is_relative_to(repo):
            return f"{venv} links into the repo's own tree, so hoglint does not run it"
        return ""

    @cached_property
    def found(self) -> ProjectPython:
        passed = self.environ.get(PROJECT_PYTHON_ENV)
        if passed:
            return ProjectPython(Path(passed), "the hoglint that started this one")
        if self.configured is not None:
            return ProjectPython(
                configured_interpreter(self.repo, self.configured), f"[discovery] python = {self.configured}"
            )
        venv = self.repo / VENV_DIR
        active = self.environ.get("VIRTUAL_ENV", "")
        if active:
            named = Path(os.path.abspath(active))
            # The repo's own `.venv`, however VIRTUAL_ENV reaches it, is refused as below, loudly.
            refused = self.refusal(venv) if os.path.realpath(named) == os.path.realpath(venv) else ""
            if refused:
                raise EngineError(
                    f"VIRTUAL_ENV names {named}, but {refused}; unset it, or name the project's Python in [discovery] python"
                )
            return ProjectPython(self.interpreter_of(named, f"VIRTUAL_ENV names {named}"), "$VIRTUAL_ENV")
        if not (venv / VENV_CONFIG).is_file() and not (venv / "bin" / "python").is_file():
            return ProjectPython.of_running()
        refused = self.refusal(venv)
        if refused:
            return ProjectPython.of_running(refused)
        return ProjectPython(self.interpreter_of(venv, f"{venv} is a virtual environment"), f"{VENV_DIR} in the repo")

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
    def handed_on() -> bool:
        """Whether the engine that started this one handed the project's Python on."""
        return ProjectLookup.running is not None and bool(ProjectLookup.running.environ.get(PROJECT_PYTHON_ENV))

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
