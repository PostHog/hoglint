"""The core reads nothing it was not handed. Between the captured inputs and the finished result,
the packs and the rule engine open no file, list no directory and start no process, except
through a service the shell hands in (`PackServices.store`, and the fact source, `FactSource`),
and no core module reads the clock.

Python's audit hooks see each file, directory, process and database access Python makes, so
this guard catches a pack or a rule that reads the disk around its inputs. Reads the Rust engine
makes itself are not Python's and are not seen here."""

from __future__ import annotations

import ast
import sys
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import hoglint
from hoglint import rule_inputs
from hoglint.cli import Commands, Run, Snapshots
from hoglint.core.analysis import FactSource
from hoglint.native import source as native_source
from hoglint.plugins import DirectoryFiles
from hoglint.rules.engine import Engine
from hoglint.source import DirectoryPackStore
from model_repo.harness import copy_tree, stub_site
from native.require import native_module

EVENTS = frozenset(
    {
        "open",
        "os.listdir",
        "os.scandir",
        "os.mkdir",
        "os.rename",
        "os.remove",
        "os.rmdir",
        "os.chmod",
        "os.utime",
        "shutil.copyfile",
        "shutil.rmtree",
        "tempfile.mkdtemp",
        "tempfile.mkstemp",
        "subprocess.Popen",
        "os.system",
        "os.posix_spawn",
        "os.exec",
        "os.fork",
        "sqlite3.connect",
        "socket.connect",
    }
)

# The modules that run between the captured inputs and the result: packs, rules, labels and
# the adapters' answers. `time.perf_counter` and `time.process_time` only time steps.
CORE = ("rules", "packs", "adapters", "labels.py", "selectors.py", "native/rules.py", "native/labels.py")
CLOCK = frozenset({("date", "today"), ("datetime", "now"), ("datetime", "utcnow"), ("time", "time")})


class IoGuard:
    """Notes each audited access while it is on. One hook per process: Python cannot remove one."""

    def __init__(self) -> None:
        self.on = False
        self.seen: list[str] = []

    def hook(self, event: str, args: tuple[Any, ...]) -> None:
        if self.on and event in EVENTS:
            self.seen.append(f"{event} {args[0] if args else ''}")

    @contextmanager
    def watching(self) -> Iterator[None]:
        before, self.on = self.on, True
        try:
            yield
        finally:
            self.on = before

    @contextmanager
    def declared(self) -> Iterator[None]:
        before, self.on = self.on, False
        try:
            yield
        finally:
            self.on = before

    def wrap(self, call: Callable[..., Any], context: Callable[[], Any]) -> Callable[..., Any]:
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            with context():
                return call(*args, **kwargs)

        return wrapped


GUARD = IoGuard()
sys.addaudithook(GUARD.hook)


def tree_run(repo: Path, work: Path, facts: FactSource | None = None) -> Run:
    tree = subprocess.run(["git", "-C", str(repo), "write-tree"], capture_output=True, text=True, check=True)
    commands = Commands(repo, work)
    if facts is not None:
        commands.runner.source.facts = facts
    try:
        with stub_site():
            return commands.runner.run(repo, repo, tree=tree.stdout.strip())
    finally:
        commands.snapshots.close()


def test_the_packs_and_the_rules_read_nothing_but_their_inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    monkeypatch.setenv("HOGLINT_PACK_MEMO", "off")
    repo = tmp_path / "repo"
    copy_tree(repo)
    (tmp_path / "cold").mkdir()
    (tmp_path / "warm").mkdir()
    # A first run imports every module and fills the stores, so the guarded run reads stored
    # summaries back as a warm run does.
    tree_run(repo, tmp_path / "cold")
    monkeypatch.setattr(native_source, "run_packs", GUARD.wrap(native_source.run_packs, GUARD.watching))
    monkeypatch.setattr(Engine, "evaluate", GUARD.wrap(Engine.evaluate, GUARD.watching))
    for name in ("read", "write", "fail"):
        monkeypatch.setattr(DirectoryPackStore, name, GUARD.wrap(getattr(DirectoryPackStore, name), GUARD.declared))
    GUARD.seen.clear()

    # The core reads facts only through the source the shell hands in: the harness's serves
    # recorded facts only, so a fact read around it (git, the disk) would fail with its path.
    run = tree_run(repo, tmp_path / "warm", FactSource.recorded())

    assert run.result.runs, "the guarded run judged no rule"
    assert GUARD.seen == []


def clock_reads(path: Path) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(path.read_text(), str(path))):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            owner = node.func.value
            name = owner.attr if isinstance(owner, ast.Attribute) else getattr(owner, "id", "")
            if (name, node.func.attr) in CLOCK:
                found.append(f"{path.name}:{node.lineno} {name}.{node.func.attr}()")
    return found


def test_no_core_module_reads_the_clock() -> None:
    root = Path(hoglint.__file__).parent
    paths = []
    for part in CORE:
        found = root / part
        paths.extend(sorted(found.rglob("*.py")) if found.is_dir() else [found])
    assert paths
    assert [read for path in paths for read in clock_reads(path)] == []


def test_empty_adapter_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:

    def unreadable(*args: Any) -> None:
        raise FileNotFoundError

    monkeypatch.setitem(rule_inputs.REGISTRY.coverage_adapters, "sample", unreadable)
    monkeypatch.setattr(rule_inputs, "open_coverage", unreadable)
    spec = SimpleNamespace(primitive="coverage", inputs=(("adapter", "sample"),))
    config: Any = SimpleNamespace(rules={"sample": spec}, levels={})
    opened = rule_inputs.RuleInputs.open_coverage(config, DirectoryFiles(tmp_path))
    assert opened[rule_inputs.coverage_key("sample", {})].error == "FileNotFoundError"


def test_repeated_config_reuses_listing(tmp_path: Path) -> None:

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    snapshots = Snapshots(tmp_path, tmp_path)
    tree = subprocess.check_output(["git", "write-tree"], cwd=tmp_path, text=True).strip()
    first = snapshots.config_of(tree)[0]
    assert snapshots.config_of(tree)[0].listing is first.listing
