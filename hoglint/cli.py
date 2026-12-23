"""hoglint command line: check, explain, query, compare, map, explain-config.

Exit codes: 0 clean, 1 violations (new findings, a ledger that is not equal to the scan, code
growth, a stale exception), 2 blocking incompleteness (a failed producer, an incomplete result
the change introduced or cannot tell from an old one, a base that pins no engine) or a config
error, 3 hoglint could not run (a missing or stale native module or extractor, an engine error,
a crash or a Rust panic), with one line on stderr. `compare` whose base engine cannot install,
start or answer exits 3 too, with its full output: it did not judge the change. An incomplete
result never hides violations: both are printed.
"""

from __future__ import annotations

import gc
import os
import csv
import sys
import json
import shlex
import shutil
import signal
import hashlib
import tomllib
import argparse
import datetime
import tempfile
import posixpath
import threading
import traceback
import subprocess
import dataclasses
from collections import Counter
from collections.abc import Callable, Hashable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from hoglint.native.changes import Capture

from hoglint import version
from hoglint.ci.cli import add_ci_parser, run_ci
from hoglint.compare import Comparer, CompareReport, RawPolicy, Scans, new_limit_sites
from hoglint.config import CONFIG_FILE, Config, ConfigError, load_config
from hoglint.config.explain import ConfigExplainer
from hoglint.config.loader import PACK_PREFIX
from hoglint.config.model import DEFAULT_INSTALL, PYTHON_SLOT, TARGET_SLOT, VERSION_SLOT, RuleSpec
from hoglint.config.schema import as_tuple
from hoglint.core.work import count, observations, zero_work
from hoglint.engine_lock import constraints, named_registries
from hoglint.facts import find_binary
from hoglint.hook import add_hook_parser, run_hook
from hoglint.index import GraphIndex, index_of
from hoglint.ledger import parsed
from hoglint.ledger.cache import ENGINES, INPUTS_STORE, POLICY_HINTS, JsonStore, RunStores, answer_key, change_store
from hoglint.ledger.couplings import CouplingScan
from hoglint.ledger.envelope import (
    ENGINE,
    ENGINE_NATIVE,
    ENGINE_SOURCES,
    NATIVE,
    PROTOCOL,
    BinaryIds,
    EngineError,
    EngineId,
    EngineSources,
    Envelope,
    Framework,
    PolicyFiles,
    policy_digest,
    short_digest,
)
from hoglint.ledger.errors import RepoRootError
from hoglint.ledger.file import (
    ABSENT,
    LedgerFile,
    LineChange,
    LineKey,
    change_row,
    grown_lines,
    is_level_line,
    render_key,
    shrunk_lines,
)
from hoglint.ledger.growth import AttributionCheck, CoreSymbols, Renames, Retargets
from hoglint.ledger.inputs import InputDigests, TreeFiles
from hoglint.ledger.listing import LINK_MODE, BlobReader, TreeListing, WorktreeStatus, check_root, git, git_env, records
from hoglint.ledger.obligations import attribute
from hoglint.ledger.records import Portable
from hoglint.ledger.removals import (
    RecordKey,
    RemovalCheck,
    RemovalResult,
    RemovalScan,
    record_line,
    records_of,
    rows_by_target,
)
from hoglint.ledger.scan import ALL_SECTIONS, Obligation, ProtocolError, ScanSummary, source_columns
from hoglint.ledger.store import ExtractorStore, SummaryStore, Unit, cache_root
from hoglint.lines import (
    STAGED_CODE_CONFIG,
    STAGED_CODE_CONFIG_WAYS,
    STAGED_CONFIG,
    UNJUDGED_CONFIG,
    LineReport,
    StagedLines,
    StagedPolicy,
    staged_config_error,
)
from hoglint.model import Finding, FindingStatus, Graph
from hoglint.native import bridge
from hoglint.native.graph import NativeGraph, NativeSymbols
from hoglint.native.labels import NativeLabeler
from hoglint.native.source import NativeGraphSource, batch_mode
from hoglint.output import FORMAT, LINE_SCOPE_FORMAT, unjudged_json
from hoglint.outputs.tach_map import TachMap
from hoglint.plugins import DirectoryFiles, RunFiles
from hoglint.project_python import ProjectLookup, ProjectPython
from hoglint.report import HOOK_VIEW, Attributed, CheckReport, Policy, ReadTimeOwners, View, plural
from hoglint.rule_inputs import RuleInputs
from hoglint.rules.base import EdgeRule
from hoglint.rules.engine import Engine, RunResult, primitive_of
from hoglint.rules.exceptions import ExceptionsFile
from hoglint.rules.page import RulePage
from hoglint.run_inputs import RunInputs, RunLoads, parse_exceptions, read_exceptions
from hoglint.source import GraphSource, active_packs, read_pack_policies
from hoglint.stamp import Stamper
from hoglint.version import DISTRIBUTION, PACKAGE_DIR
from hoglint.watched import WatchedError, WatchedSets, claimed_level, pick_level, stopped_watching, watched_answer

# The pages `hoglint help <topic>` prints; they ship in the package, so they match its version.
PAGES = PACKAGE_DIR / "pages"
# git options that turn off every hook, the ones a `core.hooksPath` names too.
NO_HOOKS = ("-c", "core.hooksPath=/dev/null")


# ── snapshots ─────────────────────────────────────────────────────


class Calls:
    """The answers of one run's git calls, each asked once by its key. `start` asks in a thread
    ahead of need, so git runs while the run does other work, such as the link, which lets go of
    the interpreter; `get` returns the answer, waiting for a started call, else asking here. An
    error is kept and raised to each `get`, where the call would have raised it."""

    THREADS = 2

    def __init__(self) -> None:
        self.answers: dict[Hashable, Future[Any]] = {}
        self.lock = threading.Lock()
        self.pool: ThreadPoolExecutor | None = None

    @staticmethod
    def fill(future: Future[Any], ask: Callable[[], Any]) -> None:
        try:
            future.set_result(ask())
        except BaseException as error:  # noqa: BLE001 — kept for `get`, which raises it
            future.set_exception(error)

    def claim(self, key: Hashable) -> tuple[Future[Any], bool]:
        """The future of `key`, and whether this caller made it and so must fill it."""
        with self.lock:
            found = self.answers.get(key)
            if found is not None:
                return found, False
            made = self.answers[key] = Future()
            return made, True

    def start(self, key: Hashable, ask: Callable[[], Any]) -> None:
        future, mine = self.claim(key)
        if not mine:
            return
        with self.lock:
            if self.pool is None:
                self.pool = ThreadPoolExecutor(self.THREADS, thread_name_prefix="hoglint-git")
            pool = self.pool
        pool.submit(self.fill, future, ask)

    def get(self, key: Hashable, ask: Callable[[], Any]) -> Any:
        future, mine = self.claim(key)
        if mine:
            self.fill(future, ask)
        return future.result()

    def close(self) -> None:
        """Waits for the calls already running, and drops the ones not started yet."""
        with self.lock:
            pool, self.pool = self.pool, None
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)


policy_hints = JsonStore(POLICY_HINTS)


class Snapshots:
    """Captures the index as a git tree, writes a tree's policy into a scratch directory, checks
    out commits, and names their trees."""

    def __init__(self, repo: Path, work_dir: Path, policies: RunLoads | None = None) -> None:
        self.repo = repo
        self.work_dir = work_dir
        self.policies = policies or RunLoads()
        self.worktrees: list[Path] = []
        self.trees: dict[str, str] = {}
        self.calls = Calls()
        self.policy_blobs: dict[str, set[str]] = {}

    def write_tree(self) -> str:
        """The index as a git tree: the one read of the index a staged run makes. Empty when the
        index holds conflicts, which no tree can hold.

        `git write-tree` takes the index's lock, which another git process or a parallel hoglint
        run may hold, so it runs on a copy of the index. Git replaces the index by renaming a
        new file over it, so the copy is one whole index."""
        index = Path(git(self.repo, "rev-parse", "--path-format=absolute", "--git-path", "index", index=True).strip())
        copy = Path(tempfile.mkdtemp(prefix="index-", dir=self.work_dir)) / "index"
        if index.is_file():
            shutil.copyfile(index, copy)
        env = {**git_env(), "GIT_INDEX_FILE": str(copy)}
        command = ["git", "-C", str(self.repo), "write-tree"]
        completed = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
        if completed.returncode == 0:
            return completed.stdout.strip()
        if "unmerged" in completed.stderr:
            return ""
        raise EngineError(f"git write-tree failed: {completed.stderr.strip()[-500:]}")

    @staticmethod
    def write_config(files: TreeFiles, target: Path) -> list[str]:
        """Writes the config and every repo file its `extends` chain names, and returns their
        paths, the ones the tree does not hold included, and the paths of the links on the way
        and the files they lead to. A file that does not parse ends the chain there; loading the
        config reports it."""
        pending = [CONFIG_FILE]
        written: set[str] = set()
        behind_links: set[str] = set()
        while pending:
            path = posixpath.normpath(pending.pop())
            if path in written:
                continue
            written.add(path)
            if files.listing.modes.get(path) == LINK_MODE:
                final, followed = files.listing.links.walk(path)
                behind_links.update([*followed, *([final] if final is not None else [])])
            files.write(target, [path])
            try:
                extends = parsed.table((target / path).read_text()).get("extends", [])
            except (OSError, tomllib.TOMLDecodeError):
                continue
            entries = [extends] if isinstance(extends, str) else extends
            pending.extend(e for e in entries if isinstance(e, str) and not e.startswith(PACK_PREFIX))
        return sorted(written | behind_links)

    def config_of(self, tree: str, files: TreeFiles | None = None) -> tuple[TreeFiles, Path, list[str]]:
        """The tree's config and the files it extends, written alone into a scratch directory,
        the tree's files to write more from, and the paths of the config's `extends` chain."""
        files = files or TreeFiles(self.policies.listings.tree(self.repo, tree))
        target = Path(tempfile.mkdtemp(prefix="policy-", dir=self.work_dir))
        paths = self.write_config(files, target)
        return files, target, paths

    def policy_of(self, tree: str, narrow: bool = False) -> tuple[Path, list[str]]:
        """The tree's policy, written alone into a scratch directory: the config and the files it
        extends, then the ledger, the exceptions and the data files the policy names; and the
        paths of those files. The code is read from the tree by blob id, so nothing else of the
        tree is written. The config is read here for those paths only (`historical`); a caller
        that checks the tree's policy loads it."""
        # A previous path list is only a hint. Git supplies every blob from the current
        # tree. An unseen extends path must be retried before validating the config.
        key = answer_key(os.fsencode(self.repo))
        hint = policy_hints.get(key) if narrow else []
        selected = None
        if not isinstance(hint, list) or not all(isinstance(path, str) for path in hint):
            hint = []
        if hint:
            selected = TreeListing.selected(self.repo, tree, hint)
        files, target, paths = self.config_of(tree, TreeFiles(selected) if selected else None)
        if selected and not set(paths).issubset(hint):
            return self.policy_of(tree)
        if not (target / CONFIG_FILE).is_file():
            return target, paths
        config = load_config(target, target / CONFIG_FILE, historical=True)
        named = [config.ledger.file, config.ledger.exceptions, *PolicyFiles(config).paths()]
        wanted = [*paths, *named]
        if selected and not set(named).issubset(hint):
            return self.policy_of(tree)
        files.write(target, named)
        self.policy_blobs[tree] = set(wanted).intersection(files.listing.blobs)
        if not selected:
            policy_hints.put(key, wanted)
        return target, wanted

    def commit(self, ref: str) -> Path:
        """A detached git worktree of the commit, so discovery can list files with git. git runs
        no hook in it: a `post-checkout` hook that installs packages or links a venv would work on
        a checkout this run deletes a moment later. `-c` on the command line wins over the
        repository's own `core.hooksPath`; a path with no hook in it turns them all off."""
        target = Path(tempfile.mkdtemp(prefix="base-", dir=self.work_dir)) / "tree"
        # Listed before git makes it, so a run stopped while git works still removes it.
        self.worktrees.append(target)
        git(self.repo, *NO_HOOKS, "worktree", "add", "--quiet", "--detach", str(target), ref)
        return target

    def remove_worktree(self, target: Path) -> None:
        """Removes a checkout this run made, and its `.git/worktrees` entry. Forced twice: a run
        stopped while `git worktree add` fills the checkout leaves it locked as `initializing`,
        and git refuses one `--force` on a locked worktree. When git cannot remove it, the
        directory is deleted and `git worktree prune` drops the entry that points at it."""
        removed = subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "remove", "-f", "-f", str(target)],
            capture_output=True,
            check=False,
            env=git_env(),
        )
        if removed.returncode == 0 and not target.exists():
            return
        shutil.rmtree(target, ignore_errors=True)
        subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "prune"], capture_output=True, check=False, env=git_env()
        )

    def close(self) -> None:
        self.calls.close()
        for target in self.worktrees:
            self.remove_worktree(target)
        self.worktrees.clear()

    def text_at(self, ref: str, path: str) -> str | None:
        """The text of a file a commit holds; None when there is no such commit or it holds no
        such file. Asked once per run. Any other git failure is an EngineError: a ledger read as
        absent would judge every finding new, and an exceptions file read as absent would allow none."""
        return self.calls.get(("text", ref, path), lambda: self.read_text(ref, path))

    def read_text(self, ref: str, path: str) -> str | None:
        tree = self.tree_of(ref)
        if not tree:
            return None
        try:
            if not git(self.repo, "ls-tree", "-z", tree, "--", path):
                return None
            return git(self.repo, "show", f"{tree}:{path}")
        except subprocess.CalledProcessError as error:
            raise EngineError(f"git cannot read {path} at {ref}: {(error.stderr or '').strip()[-500:]}") from error

    def ledger_at(self, ref: str, path: str) -> LedgerFile:
        """The ledger file a commit holds; an absent one when it holds none."""
        text = self.text_at(ref, path)
        if text is None:
            return LedgerFile(source=ABSENT)
        return LedgerFile.parse(text)

    def exceptions_at(self, ref: str, path: str, config: Config) -> ExceptionsFile:
        """The exceptions file a commit holds, read under `config`; an empty one when it holds none."""
        text = self.text_at(ref, path)
        if text is None:
            return ExceptionsFile()
        return parse_exceptions(text, config, posixpath.basename(path))

    def merge_base(self, ref: str, head: str = "HEAD") -> str:
        """Asked once per run."""
        return self.calls.get(("merge-base", ref, head), lambda: self.read_merge_base(ref, head))

    def read_merge_base(self, ref: str, head: str) -> str:
        try:
            return git(self.repo, "merge-base", ref, head).strip()
        except subprocess.CalledProcessError:
            return git(self.repo, "rev-parse", ref).strip()

    def commit_of(self, rev: str) -> str:
        """The commit `rev` names; EngineError when it names none."""
        try:
            return git(self.repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}").strip()
        except subprocess.CalledProcessError as error:
            raise EngineError(f"--head {rev}: not a commit in this repository") from error

    def paths_between(self, ref: str, commit: str) -> list[str]:
        """Paths `commit` changes against `ref`."""
        return records(git(self.repo, "diff", "-z", "--name-only", ref, commit))

    def changed_paths(self, ref: str | None, tree: str = "") -> list[str]:
        """Paths `tree` changes against HEAD, else the working tree against `ref` or HEAD."""
        if tree:
            head = self.tree_of("HEAD")
            if not head:
                return sorted(self.policies.listings.tree(self.repo, tree).paths)
            return records(git(self.repo, "diff-tree", "-r", "-z", "--name-only", head, tree))
        if ref is not None:
            return records(git(self.repo, "diff", "-z", "--name-only", ref, index=True))
        tracked = records(git(self.repo, "diff", "-z", "--name-only", "HEAD", index=True))
        untracked = records(git(self.repo, "ls-files", "-z", "--others", "--exclude-standard", index=True))
        return tracked + untracked

    def renames(self, ref: str, tree: str = "") -> list[tuple[str, str]]:
        """(old path, new path) of each file `tree` renames against `ref`, else the working tree.
        Asked once per run."""
        return self.calls.get(("renames", ref, tree), lambda: self.read_renames(ref, tree))

    def read_renames(self, ref: str, tree: str) -> list[tuple[str, str]]:
        out = []
        for line in git(self.repo, "diff", "-M", "--name-status", ref, *([tree] if tree else [])).splitlines():
            parts = line.split("\t")
            if parts and parts[0].startswith("R") and len(parts) == 3:
                out.append((parts[1], parts[2]))
        return out

    def tree_of(self, ref: str) -> str:
        """The git tree id of a commit; empty when there is none. Asked once per ref and run.

        With `--quiet`, git exits 1 and prints nothing when the ref names no commit, as for an
        unborn HEAD. Any other failure (an object git cannot read, an I/O error) is an
        EngineError: read as "no such commit", HEAD's ledger would read as absent."""
        found = self.trees.get(ref)
        if found is None:
            found = self.trees[ref] = self.calls.get(("tree", ref), lambda: self.read_tree_id(ref))
        return found

    def start_tree(self, ref: str) -> None:
        """Starts asking for the tree id of `ref` in a thread (`tree_of`)."""
        if ref not in self.trees:
            self.calls.start(("tree", ref), lambda: self.read_tree_id(ref))

    def read_tree_id(self, ref: str) -> str:
        try:
            return git(self.repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{tree}}").strip()
        except subprocess.CalledProcessError as error:
            stderr = (error.stderr or "").strip()
            if error.returncode != 1 or stderr:
                raise EngineError(f"git cannot read the commit {ref}: {stderr[-500:]}") from error
            return ""

    def clean(self) -> bool:
        return not WorktreeStatus.of(self.repo).records

    def head_tree_in_worktree(self, config: Config) -> str:
        """HEAD's tree when git status shows no change to a run input under `config` (a source,
        a declared side input, the ledger), so a run of the working tree is a run of HEAD's tree;
        empty otherwise. Any other file may differ (D40)."""
        tree = self.tree_of("HEAD")
        if not tree:
            return ""
        return "" if WorktreeStatus.of(self.repo).drift(self.policies.patterns(config).patterns.matches) else tree


# ── one run ───────────────────────────────────────────────────────


@dataclass(frozen=False, slots=True)
class Run:
    """`files_root` is where the run's rules and providers looked for files: the root that stands
    for the run's snapshot, a git tree or the working tree (see `TreeFiles.run_root`)."""

    root: Path
    config: Config
    graph: Graph
    result: RunResult
    ledger: LedgerFile
    exceptions: ExceptionsFile
    policy_root: Path | None = None
    files_root: RunFiles | None = None


@dataclass(frozen=True, slots=True)
class CompareHead:
    """The head of a comparison: its policy files, read once, and its summary. `from_store`: a
    stored summary stood in for the run, and `source` says where it came from. `result` is the
    run's, kept only for a level a group claims (`unwatched`): it holds the run's graph."""

    config: Config
    ledger: LedgerFile
    exceptions: ExceptionsFile
    files_root: RunFiles
    summary: ScanSummary
    from_store: bool
    source: str = ""
    result: RunResult | None = None


class CompareBase:
    """The base of a comparison. Its policy files and its engine lock are written alone into a
    scratch directory, as `--head` reads the head's; the whole commit is checked out only for what
    reads its code or an engine package inside the repo. When both summaries are stored, nothing
    does, and the checkout and its removal cost more than the rest of the comparison."""

    def __init__(self, snapshots: Snapshots, sha: str, tree: str) -> None:
        self.snapshots = snapshots
        self.sha = sha
        self.tree = tree
        self.policy, _ = snapshots.policy_of(tree)
        self.config: Config | None = None
        if (self.policy / CONFIG_FILE).is_file():
            self.config = load_config(self.policy, self.policy / CONFIG_FILE, historical=True)
            files = TreeFiles(snapshots.policies.listings.tree(snapshots.repo, tree))
            paths = [self.config.engine.lock]
            if self.config.engine.install is None:
                paths.append("uv.toml" if "uv.toml" in files.listing.modes else "pyproject.toml")
            files.write(self.policy, paths)
        self.root: Path | None = None

    def checkout(self) -> Path:
        if self.root is None:
            self.root = self.snapshots.commit(self.sha)
        return self.root

    def engine_root(self, engines: BaseEngines) -> Path:
        """Where `BaseEngines` reads the base engine: an engine package inside the repo is read
        from the checkout; any other engine reads only the lock file, which the policy holds."""
        if engines.current or engines.package() is None:
            return self.policy
        return self.checkout()


def core_symbols(graph: Graph) -> CoreSymbols:
    """The core's symbols (def, async def, class), the modules and the package initializers of a
    native graph."""
    symbols = graph.symbols
    if not isinstance(symbols, NativeSymbols):
        raise TypeError("core symbols are read from the native link; this graph has none")
    return declared_symbols(symbols.names, graph.modules)


def declared_symbols(names: list[str], modules: dict[str, str]) -> CoreSymbols:
    packages = frozenset(module for module, path in modules.items() if Path(path).stem == "__init__")
    return CoreSymbols(frozenset(names), frozenset(modules), packages)


class Runner:
    """Runs policy over code. One GraphIndex per graph serves every run that reads that graph."""

    def __init__(self, source: GraphSource, today: datetime.date, policies: RunLoads | None = None) -> None:
        self.source = source
        self.today = today
        self.policies = policies or RunLoads()
        self.indexes: dict[int, tuple[Graph, GraphIndex]] = {}
        # What the core of each graph `release` let go of declares, by `GraphSource.core_key`: the
        # names and modules `declared_symbols` reads. The graph holds them as a Python list and
        # dict, so keeping them keeps none of the link alive. Compare's retarget check reads them
        # after its scans have freed their graphs.
        self.released: dict[Hashable, tuple[list[str], dict[str, str]]] = {}

    def index_of(self, graph: Graph) -> GraphIndex:
        held = self.indexes.get(id(graph))
        if held is None or held[0] is not graph:
            held = self.indexes[id(graph)] = (graph, index_of(graph))
        return held[1]

    def release(self) -> None:
        """Lets go of every graph this runner and its source hold, then collects: a judged rule
        context sits in reference cycles with its graph, and a native run turns the cyclic
        collector off (`batch_mode`), so only a collection frees a graph nothing else holds.

        Each graph's declared names and modules stay, by reference (`released`): they are a
        small part of the graph, and a core link of the same snapshot costs about a scan's link."""
        if not self.indexes and not self.source.cache and not self.source.cores:
            return
        for key, graph in self.source.cores.items():
            if isinstance(graph.symbols, NativeSymbols):
                self.released[key] = (graph.symbols.names, graph.modules)
        self.indexes.clear()
        self.source.release()
        gc.collect()

    def core_symbols_of(self, code_root: Path, config: Config, tree: str = "") -> CoreSymbols:
        """The core symbols of one snapshot under `config`, as `build_core` reads them: from a graph
        with the same core that `release` let go of, else from one the source holds, else from a
        core link."""
        released = self.released.get(self.source.core_key(code_root, config, tree=tree))
        if released is not None:
            return declared_symbols(*released)
        return core_symbols(self.source.build_core(code_root, config, tree))

    def release_unless_held(self, code_root: Path, config: Config, staged: bool, tree: str) -> None:
        """Before a link `alone` asks for: every graph held goes, unless the source holds the one
        the link reads, which then serves it with no link."""
        if not self.source.holds(code_root, config, staged, tree):
            self.release()

    def files_root(self, repo: Path, tree: str, config: Config) -> TreeFiles:
        """The files of a git tree, or of the working tree when `tree` is empty, where rules and
        providers look for files (`RunFiles`). They answer whether a path exists only for the
        paths `config`'s input patterns cover. `config` is the policy as loaded, before its data
        files are anchored, as the run's key reads it."""
        inputs = self.policies.patterns(config)
        listing = (lambda: self.source.listing_of(repo, tree)) if tree else self.source.listing_of(repo, tree)
        return TreeFiles(listing, self.source.work_dir, inputs.patterns, inputs.plugin_patterns, self.source.stores)

    def evaluate(
        self, config: Config, code_root: Path, policy_root: Path, alone: bool = False
    ) -> tuple[Graph, RunResult]:
        """One policy over the working tree of one code root, with no ledger and no exceptions.
        `alone`: as in `run`."""
        judged = PolicyFiles(config).anchored(policy_root, code_root)
        if alone:
            self.release_unless_held(code_root, judged, False, "")
        graph = self.source.build(code_root, judged)
        files = self.files_root(code_root, "", config)
        engine = Engine(judged, graph, RuleInputs.capture(judged, files), self.index_of(graph))
        return graph, engine.evaluate()

    def run(
        self,
        policy_root: Path,
        code_root: Path | None = None,
        staged: bool = False,
        rewrite_ledger: bool = False,
        tree: str = "",
        ledger: LedgerFile | None = None,
        files_root: RunFiles | None = None,
        historical: bool = False,
        exceptions: ExceptionsFile | None = None,
        config: Config | None = None,
        capture: Capture | None = None,
        alone: bool = False,
    ) -> Run:
        """Policy (config, ledger, exceptions) from one root, code from another, or both from one.

        The policy's data files are read from the policy root, whatever the code root. `tree`
        reads the code and every side input from that git tree by blob id; without it they come
        from the code root's working tree as git sees it. `files_root` is the snapshot's root when
        the caller made one. `config`, `ledger` and `exceptions` stand in for the policy root's files when the
        caller already read them. With `rewrite_ledger` the run is judged against the ledger it
        would write, not the file. `historical`: the policy is a base commit's (`load_config`).
        `capture` records the run's link into the change store when a quick check's first run
        passes it (hoglint/focused/check.py), or links the run from a stored root when a reader
        passes it (`root_reader`). `alone`: no graph the runner held before stays alive while this
        run links, as a graph is about as large as a whole run's peak; `compare` asks it of each of
        its scans, as each reads only its own graph."""
        inputs = self.inputs(policy_root, code_root, staged, tree, ledger, files_root, historical, exceptions, config)
        if alone:
            self.release_unless_held(inputs.code_root, inputs.judged, staged, tree)
        graph = self.source.build(inputs.code_root, inputs.judged, staged, tree, inputs.packs, capture)
        rules = inputs.rules
        if capture is not None and capture.records(tree, self.source.stores):
            rules = dataclasses.replace(rules, images=capture.images, delta=capture.rule_base())
            if capture.invalidate is not None:
                discard = capture.invalidate

                def invalidate() -> None:
                    self.indexes.pop(id(graph), None)
                    discard()

                capture.invalidate = invalidate
        engine = Engine(inputs.judged, graph, rules, self.index_of(graph))
        try:
            result = engine.evaluate(inputs.ledger, inputs.exceptions, rewrite_ledger)
        except ConfigError as error:
            # An anchored data file is an absolute path; the problem names it as the config does.
            portable = Portable.of(policy_root)
            raise ConfigError([portable.text(problem) for problem in error.problems]) from None
        if observations.get() is not None:
            if isinstance(graph, NativeGraph):
                count("names_resolved", graph.link.names_resolved())
            count("rows_built", sum(len(one.findings) for one in result.runs.values()))
        return Run(
            inputs.code_root,
            inputs.config,
            graph,
            result,
            result.ledger or inputs.ledger,
            inputs.exceptions,
            policy_root,
            inputs.rules.files,
        )

    def inputs(
        self,
        policy_root: Path,
        code_root: Path | None,
        staged: bool,
        tree: str,
        ledger: LedgerFile | None,
        files_root: RunFiles | None,
        historical: bool,
        exceptions: ExceptionsFile | None,
        config: Config | None = None,
        scoped: bool = False,
    ) -> RunInputs:
        """What a run reads besides its sources' facts, captured once before the graph is built
        (`RunInputs`); the arguments are `run`'s. A `scoped` run is the quick check's
        (`RuleInputs.capture`)."""
        code_root = code_root or policy_root
        config = config or self.policies.config(policy_root, historical)
        files_root = files_root or self.files_root(code_root, tree, config)
        judged = PolicyFiles(config).anchored(policy_root, code_root, always=bool(tree))
        if ledger is None:
            ledger = LedgerFile.read(policy_root / config.ledger.file)
        if exceptions is None:
            exceptions = self.policies.exceptions(policy_root, historical)
        listing = self.source.listing_of(code_root, tree)
        packs = read_pack_policies(active_packs(judged), listing)
        rules = RuleInputs.capture(judged, files_root, scoped)
        return RunInputs(code_root, config, judged, ledger, exceptions, packs, rules)


def native_id_of(crate: Path) -> str:
    """The `[native]` id of a crate's sources."""
    sources = EngineSources.read(crate)
    if sources is None:
        raise EngineError(f"{crate} has no {ENGINE_SOURCES}: the engine predates run summary protocol {PROTOCOL}")
    return sources.digest(NATIVE)


def summary_of(
    run: Run,
    envelope: Envelope,
    scope: frozenset[str] = frozenset(),
    with_triples: bool = True,
    touched: set[str] | None = None,
) -> ScanSummary:
    roots = (run.policy_root or run.root, run.root, run.files_root.root if run.files_root else run.root)
    return ScanSummary.from_run(
        run.result, run.graph, envelope, scope, with_triples, roots, run.exceptions, run.ledger, touched
    )


# ── rendering ─────────────────────────────────────────────────────


def where(finding: Finding) -> str:
    if finding.site is None:
        return ""
    return f"{finding.site.path}:{finding.site.line}"


def policy_note(written: dict[str, str], name: str) -> str:
    """Where a selector's text came from when the config wrote it from a shape policy, so `explain`
    never shows text that is in no file."""
    return f"  ({written[name]})" if name in written else ""


def finding_line(finding: Finding) -> str:
    owners = f"  [{', '.join(finding.owners)}]" if finding.owners else ""
    return f"{finding.rule}  {' '.join(finding.identity)}\n    {finding.message}  {where(finding)}{owners}"


# What `--write-ledger` tells the reader of lines it does not add without the switch.
RECORD_GROWTH_WAY_OUT = (
    "new debt needs a person: fix the findings, or stop and tell the person; a person who accepts "
    "the debt, or a policy change that finds more, records it with --write-ledger --record-growth"
)
DROP_LEVELS_WAY_OUT = (
    "a group that loses a level needs a person: fix the code so the group passes the level again, "
    "or stop and tell the person; a person who lets the group lose the level runs `hoglint ledger shrink --drop-levels` "
    "(or `hoglint check --write-ledger --drop-levels`)"
)
# What a command that could not run at all prints, in one line (D104.3, D111). The hook's command
# lets the commit through on exit 3; CI runs the full check.
COULD_NOT_RUN = 3
# The verdict of `--json` when the config cannot be read; each problem is one of its rows.
CONFIG_ERROR = "hoglint: the config has an error, so hoglint cannot decide."
MERGE_CONFLICTS = "the index holds merge conflicts, so there is no staged tree to check"
UNDECIDED = "hoglint: the index holds merge conflicts, so hoglint cannot decide."
HOOK_COULD_NOT_RUN = (
    "hoglint did not check this commit, because hoglint could not run: {reason}. The commit continues. "
    "CI runs the full check. To repair hoglint, see `hoglint help hook`."
)
COMMAND_COULD_NOT_RUN = "hoglint could not run: {reason}. To repair hoglint, see `hoglint help hook`."
TRACEBACK_ENV = "HOGLINT_TRACEBACK"
# `query`'s status of a new row of an advisory rule: such a row never blocks, so `new` keeps only
# the rows that do, as `check` counts them.
ADVISORY_STATUS = "advisory"
# ── engines and baselines ─────────────────────────────────────────


class LocalEngine:
    """The engine this process runs: its id, its extractor, and the envelope of one of its runs."""

    def __init__(
        self, digests: InputDigests | None = None, stores: RunStores | None = None, policies: RunLoads | None = None
    ) -> None:
        self.name = ENGINE_NATIVE
        self.frameworks: dict[tuple[str, ...], str] = {}
        # The command's policy loads, shared with its runs, so each root's policy is read once.
        self.policies = policies or RunLoads()
        self.digests = digests or InputDigests(cache_root(), stores, self.policies.listings)

    @cached_property
    def binary(self) -> Path:
        try:
            return find_binary()
        except FileNotFoundError as error:
            raise EngineError(str(error)) from error

    @cached_property
    def native_id(self) -> str:
        """The `[native]` id the extractor binary was built from."""
        return BinaryIds.of(self.binary, NATIVE)

    @cached_property
    def id(self) -> str:
        crate = EngineId.crate_of(PACKAGE_DIR)
        if crate is not None:
            return EngineId.of_running(crate, self.name)
        return EngineId.installed(self.name, BinaryIds.of(self.binary, ENGINE))

    def framework(self, config: Config) -> str:
        packages = Framework.packages_of(config)
        if packages not in self.frameworks:
            self.frameworks[packages] = Framework.digest(packages)
        return self.frameworks[packages]

    def inputs(self, repo: Path, tree: str, config: Config) -> str:
        """The inputs digest of a git tree under `config`; empty when there is no tree."""
        return self.digests.of(repo, tree, self.policies.patterns(config).patterns)

    def envelope(self, run: Run, tree: str) -> Envelope:
        """The envelope of a run whose inputs are those of `tree` in the run's repo."""
        root = run.policy_root or run.root
        policy = policy_digest(run.config, run.exceptions.raw, run.exceptions.problems, root)
        return Envelope(self.inputs(run.root, tree, run.config), self.id, policy, self.framework(run.config))

    def envelope_at(
        self,
        policy_root: Path,
        repo: Path,
        tree: str,
        historical: bool = False,
        loaded: tuple[Config, ExceptionsFile] | None = None,
    ) -> tuple[Envelope, Config]:
        """The envelope a run of `tree` in `repo` under the policy at `policy_root` would have,
        before the run. `loaded` supplies the config and exceptions already read from that root.
        `historical`: the policy is a base commit's (`load_config`)."""
        if loaded is None:
            config = load_config(policy_root, policy_root / CONFIG_FILE, historical=historical)
            exceptions = read_exceptions(policy_root / config.ledger.exceptions, config)
        else:
            config, exceptions = loaded
        policy = policy_digest(config, exceptions.raw, exceptions.problems, policy_root)
        return Envelope(self.inputs(repo, tree, config), self.id, policy, self.framework(config)), config


# Variables that point a process at an engine's sources, extractor or native module: passed on to
# a pinned engine, they would run this engine's code under the pinned engine's name.
ENGINE_LOCATORS = frozenset(
    {"PYTHONPATH", "HOGLINT_FACTS_BIN", "HOGLINT_NATIVE_DIR", "HOGLINT_BASE_FACTS_BIN", "CARGO_TARGET_DIR"}
)


# How the project's Python runs an installed engine: its target as a site directory, so the
# `.pth` files its dependencies install run (meteorjson provides `orjson` through one), which a
# directory on PYTHONPATH alone never runs. PYTHONPATH keeps the target first on the path.
RUN_INSTALLED = (
    "import runpy, site, sys; site.addsitedir(sys.argv.pop(1)); "
    "runpy.run_module('hoglint', run_name='__main__', alter_sys=True)"
)


@dataclass(frozen=True, slots=True)
class BaseEngine:
    """The engine of the base commit, and how its `scan` runs: `command` starts its `hoglint`, with
    `env` as the whole environment and `cwd` as the directory. No command means this process's
    own engine."""

    id: str
    command: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    cwd: Path | None = None

    @property
    def in_process(self) -> bool:
        return not self.command


# `compare --base-engine`: the engine that scans the base. `pinned` is the base commit's own (its
# lock file's version, or its checkout's sources); `current` is this process's engine, for a replay
# over commits that pin an older engine. HOGLINT_BASE_ENGINE sets the default.
BASE_ENGINE_PINNED = "pinned"
BASE_ENGINE_CURRENT = "current"
BASE_ENGINE_ENV = "HOGLINT_BASE_ENGINE"
# Marks the inputs digest of compare's run of base code under the head's policy. That run reads no
# ledger and no exceptions, so it must never stand in for a check of the same tree, nor a check for it.
BASE_UNDER_HEAD = "base code under the head policy, with no ledger and no exceptions"


class LockPin:
    """The hoglint version a lock file pins: the version of its `[[package]]` entry named hoglint."""

    @staticmethod
    def read(lock: Path) -> str | None:
        """None when the file or its hoglint entry is absent. A file that does not read, or that
        pins more than one version, is an EngineError: the base engine is unknown, not absent."""
        return LockPin.load(lock)[0]

    @staticmethod
    def load(lock: Path) -> tuple[str | None, list[dict[str, Any]]]:
        """Read the version and its dependency graph from the same lock bytes."""
        try:
            data = parsed.table(lock.read_text())
        except FileNotFoundError:
            return None, []
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
            raise EngineError(
                f"{lock.name} does not read, so the {DISTRIBUTION} it pins is unknown: {error}"
            ) from error
        packages = [e for e in data.get("package", []) if isinstance(e, dict)]
        entries = [e for e in packages if e.get("name") == DISTRIBUTION]
        versions = sorted({str(entry.get("version", "")) for entry in entries})
        if not versions:
            return None, []
        if len(versions) > 1 or not versions[0]:
            raise EngineError(f"{lock.name} pins {DISTRIBUTION} at {versions}, so the base engine is unknown")
        return versions[0], packages

    running = staticmethod(version.running)

    @staticmethod
    def refuse_another(lock: Path) -> None:
        """An installed engine judges only a tree that pins it, or pins no hoglint: a tree that
        pins another version is an EngineError (exit 3), so a stale or newer install never passes
        a tree it was not made for. A source checkout runs whatever it is, so it is not asked."""
        if not BaseEngines.installed():
            return
        pinned = LockPin.read(lock)
        running = LockPin.running()
        if pinned is not None and running is not None and pinned != running:
            raise EngineError(f"{DISTRIBUTION} {running} is installed, this tree pins {pinned}; run `uv sync`")


class Version(argparse.Action):
    """`hoglint --version`. The one source is `[project] version` in pyproject.toml: a checkout
    reads it there, an installed wheel from its metadata, as `LockPin.running` does. It is read
    only when asked, so no other command pays for the lookup."""

    number = staticmethod(version.number)
    text = staticmethod(version.text)

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: str | Sequence[Any] | None,
        option_string: str | None = None,
    ) -> None:
        sys.stdout.write(self.text() + "\n")
        parser.exit()


# The distributions an engine install holds, one dist-info name per line, written when the
# install is done: a kept install is whole only when each one listed is.
INSTALLED = ".hoglint-installed"


class EngineInstalls:
    """The engines base commits pin, each installed by `[engine] install` with its dependencies
    under `engines/` by version, project Python and, for hash-checked installs, the digest
    of the locked constraints. A base engine is
    installed for and runs from there under the project's Python (hoglint/project_python.py), so
    it reads the third-party sources the head engine reads: an engine reads its own interpreter's
    site-packages. In an environment of its own it would miss them, fail its producers, and make
    the head's unknowns look introduced. Its dependencies come from the install, never from the
    project's environment, which need not hold them; their compiled parts fit one Python version,
    which the directory names. An install of an older engine without its dependencies sat in
    `engines/<version>`, a name this one never reads.

    A kept install is used only when every distribution its install listed (`INSTALLED`) is there,
    with every file its RECORD lists at its size. The cache
    root's prune removes an install whole, by its last use (`Unit`), which each use marks: its
    files keep the old times the wheel gave them. A cache that cannot hold an install only costs a
    fresh install in the run's work directory."""

    def __init__(self, repo: Path, work_dir: Path, root: Path | None = None) -> None:
        self.repo = repo
        self.work_dir = work_dir
        self.root = root or cache_root() / ENGINES

    @staticmethod
    def command(template: str, version: str, target: Path) -> list[str]:
        """The install command: the template's words, each with its slots filled, so a path with
        a space stays one word."""
        slots = {VERSION_SLOT: version, TARGET_SLOT: str(target), PYTHON_SLOT: str(ProjectPython.current().executable)}
        words = []
        for template_word in shlex.split(template):
            word = template_word
            for slot, value in slots.items():
                word = word.replace(slot, value)
            words.append(word)
        return words

    @staticmethod
    def records_whole(target: Path, infos: list[str], version: str) -> bool:
        """Whether `infos` (dist-info directory names) hold `version` and every file the RECORD of
        each lists is in `target` at the size it gives."""
        if f"{DISTRIBUTION}-{version}.dist-info" not in infos:
            return False
        try:
            for info in infos:
                for path, _, size in csv.reader((target / info / "RECORD").read_text().splitlines()):
                    if size and (target / path).stat().st_size != int(size):
                        return False
        except (OSError, ValueError):
            return False
        return True

    @staticmethod
    def whole(target: Path, version: str) -> bool:
        """Whether `target` holds whole every distribution its install listed (`INSTALLED`,
        written last). A dependency that went together with its dist-info is still on the list,
        so that install is not whole; nor is one without the list."""
        try:
            infos = (target / INSTALLED).read_text().split()
        except (OSError, ValueError):  # ValueError: a list that is no UTF-8 text
            return False
        return EngineInstalls.records_whole(target, infos, version)

    @staticmethod
    def for_project(version: str) -> str:
        """The engine at `version` and the project's Python it is installed for, as a message names them."""
        project = ProjectPython.current()
        return f"{DISTRIBUTION}=={version} for Python {project.version()}, {project.describe()}"

    def install(self, version: str, template: str, target: Path, locked: str, registries: tuple[str, ...] = ()) -> None:
        """An install that does not run, fails or leaves a file out is an EngineError. A project's
        Python that the engine's version does not support fails here: the installer says why."""
        command = self.command(template, version, target)
        env = git_env()
        if locked:
            # Constraints restrict the files uv may choose without making every optional
            # or platform-specific dependency a direct requirement.
            # A source build could run a backend outside the locked dependency graph.
            # Project-wide constraints and release cutoffs can contradict the base lock.
            command.extend(["--no-config", "--require-hashes", "--no-build", "--constraints", "-"])
            for key in ("UV_CONFIG_FILE", "UV_EXCLUDE_NEWER", "UV_EXCLUDE_NEWER_PACKAGE", "UV_OVERRIDE"):
                env.pop(key, None)
            if registries and (len(registries) > 1 or registries[0].rstrip("/") != "https://pypi.org/simple"):
                command.append(f"--default-index={registries[0]}")
            if len(registries) > 1:
                # A higher-priority index can have the name without the pinned version.
                # Every candidate still needs the exact pin and a matching wheel hash.
                command.append("--index-strategy=unsafe-best-match")
                command.extend(f"--index={url}" for url in registries[1:])
        try:
            completed = subprocess.run(
                command, cwd=self.repo, input=locked or None, capture_output=True, text=True, check=False, env=env
            )
        except OSError as error:
            shutil.rmtree(target, ignore_errors=True)
            raise EngineError(
                f"the base engine {self.for_project(version)} did not install ({command[0]}): {error}"
            ) from error
        infos = sorted(info.parent.name for info in target.glob("*.dist-info/RECORD"))
        if completed.returncode != 0 or not self.records_whole(target, infos, version):
            shutil.rmtree(target, ignore_errors=True)
            raise EngineError(
                f"the base engine {self.for_project(version)} did not install (exit {completed.returncode}):\n"
                f"{completed.stderr[-2000:]}"
            )
        (target / INSTALLED).write_text("".join(f"{info}\n" for info in infos))

    def kept(self, version: str, locked: str = "") -> Path:
        suffix = "-wheels-" + hashlib.sha256(locked.encode()).hexdigest() if locked else ""
        return self.root / f"{version}-py{ProjectPython.current().version()}{suffix}"

    def keep(self, version: str, fresh: Path, kept: Path) -> Path:
        """Puts a fresh install where a missing or broken one was, and returns where it is now.
        Another run may have put a whole one there meanwhile; then that one is used."""
        if self.whole(kept, version):
            shutil.rmtree(fresh, ignore_errors=True)
            Unit.mark_used(kept)
            return kept
        try:
            if kept.exists():
                shutil.rmtree(kept)
            fresh.rename(kept)
        except OSError:
            return fresh
        Unit.mark_used(kept)
        return kept

    def target(self, version: str, template: str, locked: str = "", registries: tuple[str, ...] = ()) -> Path:
        """The directory that holds `version`: the kept install when it is whole, else a fresh one."""
        kept = self.kept(version, locked)
        if self.whole(kept, version):
            Unit.mark_used(kept)
            return kept
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            fresh = Path(tempfile.mkdtemp(prefix=".install-", dir=self.root))
        except OSError:
            fresh = Path(tempfile.mkdtemp(prefix="engine-", dir=self.work_dir))
        self.install(version, template, fresh, locked, registries)
        return self.keep(version, fresh, kept)


class Terminated(BaseException):
    """SIGTERM, raised in the main thread so the run unwinds: its checkouts and work directory are
    removed on the way out. A BaseException, so no `except Exception` on the way swallows it."""


class SigtermDeferred:
    """Holds back a SIGTERM while the run removes its checkouts or its work directory: a
    `Terminated` raised inside `git worktree remove` would leave the `.git/worktrees` entry
    registered and skip the checkouts after it. A TERM that arrives meanwhile is recorded; on exit
    the previous handler is back and the TERM is sent again, so it acts through that handler.
    Outside the main thread, where no handler can be set, nothing changes."""

    def __init__(self) -> None:
        self.held = False
        self.received = False
        self.previous: Any = None

    def record(self, signum: int, frame: object) -> None:
        self.received = True

    def __enter__(self) -> SigtermDeferred:
        if threading.current_thread() is threading.main_thread():
            self.previous = signal.signal(signal.SIGTERM, self.record)
            self.held = True
        return self

    def __exit__(self, *exc_info: object) -> None:
        if not self.held:
            return
        signal.signal(signal.SIGTERM, signal.SIG_DFL if self.previous is None else self.previous)
        if self.received:
            signal.raise_signal(signal.SIGTERM)


class BaseEngines:
    """Pins the engine a base commit's scan runs. A source checkout inside the repo runs the base's
    own Python sources with an extractor built from the base's own extractor sources. An installed
    engine, even one in a virtual environment inside the repo, runs the version the base pins in
    its lock file (D15), installed by `EngineInstalls`.
    An engine that cannot run as pinned is an EngineError, which compare reports with its full
    output as a change it did not judge (exit 3)."""

    def __init__(self, repo: Path, work_dir: Path, local: LocalEngine, extractors: ExtractorStore) -> None:
        self.repo = repo
        self.work_dir = work_dir
        self.local = local
        self.extractors = extractors
        self.installs = EngineInstalls(repo, work_dir)
        # `compare --base-engine current`: every base runs in this process with this engine.
        self.current = False

    def package(self) -> Path | None:
        """The engine package relative to the repo when this engine is a source checkout inside
        it. None for an installed engine wherever it sits: a virtual environment inside the
        checkout holds an installed engine, which runs the version the base pins, as CI does."""
        if self.installed():
            return None
        repo = self.repo.resolve()
        return PACKAGE_DIR.relative_to(repo) if PACKAGE_DIR.is_relative_to(repo) else None

    @staticmethod
    def installed() -> bool:
        """Whether this engine is installed: no crate sits next to its package. A source checkout
        run from outside the repo has a crate, and no version a lock file could name."""
        return EngineId.crate_of(PACKAGE_DIR) is None

    # How long a base engine stopped by a forwarded TERM gets to remove its checkouts and exit. A
    # hook's watchdog sends KILL a few seconds after its TERM (five, in one repo's hook), and this run
    # still has its own checkout to remove after the base engine exits.
    STOP_GRACE_SECONDS = 3

    @staticmethod
    def run(engine: BaseEngine, args: list[str]) -> subprocess.CompletedProcess[str]:
        """Runs the base engine's `hoglint` with `args`; a command that does not start is an EngineError.
        A TERM to this run (`Terminated`) is passed on to the base engine, which unwinds through its
        own handler and removes its work directory and checkouts; it is killed only when it does not
        exit in time. `subprocess.run` would kill it at once and leave them behind."""
        command = [*engine.command, *args]
        try:
            process = subprocess.Popen(
                command,
                # The base checkout holds no environment: the engine gets the project's Python.
                env={**engine.env, **ProjectLookup.child_env()},
                cwd=engine.cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        except OSError as error:
            raise EngineError(f"the base engine did not start ({' '.join(engine.command)}): {error}") from error
        with process:
            try:
                stdout, stderr = process.communicate()
            except Terminated:
                process.terminate()
                try:
                    process.communicate(timeout=BaseEngines.STOP_GRACE_SECONDS)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()
                raise
            except BaseException:
                process.kill()
                raise
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)

    @staticmethod
    def installed_engine(target: Path) -> BaseEngine:
        """The engine installed in `target`, run by the project's Python with `target` first on its
        path and without this engine's locators, so it finds its own module, dependencies and
        extractor ahead of any the project's environment holds, and that environment's packages.
        `RUN_INSTALLED` adds `target` as a site directory, so the `.pth` files of its dependencies
        run. It runs in `target`, so no package in the repo shadows it."""
        env = {name: value for name, value in git_env().items() if name not in ENGINE_LOCATORS}
        env["PYTHONPATH"] = str(target)
        return BaseEngine("", (str(ProjectPython.current().executable), "-c", RUN_INSTALLED, str(target)), env, target)

    def pinned(self, base_root: Path, config: Config) -> BaseEngine | None:
        """The installed engine at the version the base pins in `[engine] lock`: this process when
        it runs that version, else that version installed by `[engine] install`, which is asked
        for its id before any scan, so its summaries are stored and found under its own id. None
        when the base pins no version."""
        version, packages = LockPin.load(base_root / config.engine.lock)
        if version is None:
            return None
        if version == LockPin.running():
            return BaseEngine(self.local.id)
        template = config.engine.install
        locked, registries = constraints(packages, DISTRIBUTION) if template is None else ("", ())
        registries = named_registries(base_root, registries)
        engine = self.installed_engine(self.installs.target(version, template or DEFAULT_INSTALL, locked, registries))
        completed = self.run(engine, ["engine-id"])
        printed = completed.stdout.split()
        if completed.returncode != 0 or not printed:
            raise EngineError(
                f"the base engine {EngineInstalls.for_project(version)} gave no engine id (exit {completed.returncode}):\n"
                f"{completed.stderr[-2000:]}"
            )
        return dataclasses.replace(engine, id=printed[-1])

    def id_of(self, base_root: Path, config: Config) -> str | None:
        """The id of the engine a checkout holds or pins under its `config`; None when it predates
        the engine."""
        package = self.package()
        if package is not None:
            if not (base_root / package).is_dir():
                return None
            return EngineId.of(base_root / package.parent, self.local.name)
        if not self.installed():
            return self.local.id
        pinned = self.pinned(base_root, config)
        return None if pinned is None else pinned.id

    def of(self, base_root: Path, config: Config) -> BaseEngine | None:
        """None when the base's engine is not found: it holds no engine package of the repo, or it
        pins no version of the installed engine (`unscanned` says why). With `current`, this
        process's engine, whatever the base pins."""
        if self.current:
            return BaseEngine(self.local.id)
        package = self.package()
        if package is None:
            return self.pinned(base_root, config) if self.installed() else BaseEngine(self.local.id)
        engine_id = self.id_of(base_root, config)
        if engine_id is None:
            return None
        crate = package.parent
        self.check_local(crate)
        if engine_id == self.local.id:
            return BaseEngine(engine_id)
        binary = self.binary(native_id_of(base_root / crate), crate)
        env = {**git_env(), "PYTHONPATH": str(base_root / crate), "HOGLINT_FACTS_BIN": str(binary)}
        # A source checkout's base runs with this interpreter's native module, built for it alone.
        return BaseEngine(engine_id, (sys.executable, "-m", "hoglint"), env)

    def unscanned(self, base_root: Path, config: Config) -> str:
        """Why `of` found no engine for a base that has a config. A base that pins no version has
        an unknown engine, which is never a skip, so compare cannot decide (exit 2): it pins one,
        or `--base-engine current` scans it with this engine. A pin this run cannot read, or one a
        source checkout inside the repo cannot find in the base (it looks for its own package
        there, while an installed engine runs the pin), is a base engine that cannot run: an
        EngineError, so compare did not judge the change (exit 3)."""
        version = LockPin.read(base_root / config.engine.lock)
        if version is None:
            return (
                f"the base has {CONFIG_FILE} but pins no {DISTRIBUTION} in {config.engine.lock}, so its engine is "
                f"unknown. Pin {DISTRIBUTION} there, or pass --base-engine current to scan the base with this engine."
            )
        raise EngineError(
            f"the base pins {DISTRIBUTION} {version} in {config.engine.lock}, but this {DISTRIBUTION} is a source "
            f"checkout at {self.package()} in the repo, and the base holds no engine there. Run hoglint from an "
            f"installed engine outside the repo, as CI does, or pass --base-engine current to scan the base with this engine."
        )

    def check_local(self, crate: Path) -> None:
        """This checkout's extractor must be built from its own Rust sources (`[native]`; a Python
        edit needs no rebuild), and it is kept for later bases. A checkout without its source list
        runs an extractor it does not describe, so there is nothing to check."""
        if EngineSources.read(self.repo / crate) is None:
            return
        expected = native_id_of(self.repo / crate)
        if expected != self.local.native_id:
            raise EngineError(
                f"{self.local.binary} was built from native sources {self.local.native_id}, but the sources in "
                f"{crate} are {expected}; rebuild it with {crate}/bin/build"
            )
        self.extractors.keep(self.local.binary, expected)

    def binary(self, native_id: str, crate: Path) -> Path:
        override = os.environ.get("HOGLINT_BASE_FACTS_BIN")
        if override:
            found = BinaryIds.of(Path(override), NATIVE)
            if found != native_id:
                raise EngineError(f"HOGLINT_BASE_FACTS_BIN is native build {found}; the base needs {native_id}")
            return Path(override)
        if native_id == self.local.native_id:
            return self.local.binary
        stored = self.extractors.find(native_id)
        if stored is not None:
            return stored
        raise EngineError(
            f"no hoglint-facts binary of native build {native_id} for the base engine: build {crate}/bin/build "
            f"in a checkout of the base commit and copy the binary it prints to {self.extractors.path(native_id)}, "
            "or set HOGLINT_BASE_FACTS_BIN"
        )

    def scan(
        self, engine: BaseEngine, base_root: Path, code_root: Path, tree: str, scope: frozenset[str]
    ) -> ScanSummary:
        """Runs `hoglint scan` of the base engine in its own process and reads its summary."""
        if engine.in_process:
            raise EngineError("the base engine runs in this process; it has no scan command to call")
        work = Path(tempfile.mkdtemp(prefix="base-scan-", dir=self.work_dir))
        out, scope_file = work / "scan.json", work / "scope.json"
        scope_file.write_text(json.dumps(sorted(scope)))
        args = ["--repo", str(base_root), "--engine", self.local.name, "scan", "--code-root", str(code_root)]
        args += ["--out", str(out), "--tree", tree, "--scope", str(scope_file)]
        completed = self.run(engine, args)
        if completed.returncode != 0 or not out.is_file():
            raise EngineError(f"the base engine failed (exit {completed.returncode}):\n{completed.stderr[-2000:]}")
        try:
            summary = ScanSummary.read(out)
        except ProtocolError as error:
            raise EngineError(f"the base engine wrote a summary this engine cannot read: {error}") from error
        if summary.envelope.engine != engine.id:
            raise EngineError(f"the base engine ran as {summary.envelope.engine}, not as the pinned {engine.id}")
        return summary


@dataclass(frozen=True, slots=True)
class Baseline:
    """What one check run attributes its incomplete results against.

    `envelope` is the run's own key: its inputs are those of the tree the run reads, the staged
    tree's for a staged run, so the run's summary is stored for the next commit, and HEAD's for a
    working tree that holds HEAD's inputs. A run of the working tree itself has none, so it is
    never stored and never read from the store. `reference` is None when the run itself is the baseline (`is_self`) or
    when there is no commit to compare with. `config` is the run's policy, as the key read it. `ref` names the commit
    `against` describes, without where its scan came from. `deferred`: HEAD's summary is not in the
    store and was not computed yet (`Baselines.resolve` computes it, under the key `head`); until
    then the run's unknowns are unattributed."""

    envelope: Envelope
    against: str
    config: Config
    reference: dict[Obligation, list[str]] | None = None
    is_self: bool = False
    staged: bool = False
    ref: str = "HEAD"
    deferred: bool = False
    head: Envelope | None = None


class Baselines:
    """Introduced versus inherited outside compare. The baseline is HEAD's tree under the same
    engine and policy as the run, so a policy change never counts as introduced by code. It comes
    from the per-machine summary cache; else the run itself is HEAD; else HEAD's tree is evaluated
    once by blob id, with no checkout, and stored. A staged run stores its own summary under the
    inputs of the index's tree, so the next commit finds its baseline in the cache. A commit that
    changes no input has HEAD's key, so the run is its own baseline."""

    def __init__(self, snapshots: Snapshots, engine: LocalEngine, store: SummaryStore, today: datetime.date) -> None:
        self.today = today
        self.snapshots = snapshots
        self.repo = snapshots.repo
        self.work_dir = snapshots.work_dir
        self.engine = engine
        self.store = store
        # The problems of a config error that a run of HEAD's tree gave, by policy root and tree.
        # A failed run is never stored, so without this the check's config error path would
        # evaluate HEAD's whole tree a second time.
        self.config_problems: dict[tuple[Path, str], list[str]] = {}

    def prepare(
        self,
        policy_root: Path,
        tree: str,
        staged: bool,
        defer: bool = False,
        diff: StagedLines | None = None,
        loaded: tuple[Config, ExceptionsFile] | None = None,
    ) -> Baseline:
        """`tree` is the tree the run reads: a staged run's, written from the index, or HEAD's for
        a working tree that holds HEAD's inputs; empty for a run of the working tree itself. With
        `defer`, a summary the store misses is not computed here but by `resolve`, when the run
        turns out to need it. `diff` supplies the staged changes against HEAD and `loaded`
        the config and exceptions from the same policy root."""
        head_tree = self.snapshots.tree_of("HEAD")
        wanted, config = self.engine.envelope_at(policy_root, self.repo, head_tree, loaded=loaded)
        own = wanted
        inherited = diff is not None and self.engine.digests.inherit(
            head_tree, tree, self.engine.policies.patterns(config).patterns, diff.paths
        )
        if not inherited:
            own = dataclasses.replace(wanted, inputs=self.engine.inputs(self.repo, tree, config))
        if not head_tree:
            return Baseline(own, "nothing (no commit yet)", config, staged=staged, ref="nothing")
        short = head_tree[:12]
        stored = self.store.get(wanted, frozenset({"envelope", "incompletes"}))
        if stored is not None:
            against = f"HEAD (tree {short}, stored summary)"
            return Baseline(own, against, config, stored.obligations(), staged=staged)
        if own.inputs == wanted.inputs:
            this_run = f"HEAD (tree {short}, this run)"
            return Baseline(own, this_run, config, is_self=True, staged=staged)
        deferred = Baseline(
            own, f"HEAD (tree {short}, not computed)", config, staged=staged, deferred=True, head=wanted
        )
        return deferred if defer else self.resolve(deferred, policy_root)

    def resolve(self, baseline: Baseline, policy_root: Path) -> Baseline:
        """A deferred baseline with HEAD's summary computed by one run of HEAD's tree and stored;
        any other baseline as it is."""
        if not baseline.deferred or baseline.head is None:
            return baseline
        head_tree = self.snapshots.tree_of("HEAD")
        summary = self.evaluate(policy_root, baseline.config.ledger.file, head_tree, baseline.head, baseline.staged)
        # The baseline's graph sits in reference cycles (a rule's findings hold the rule), and a
        # native run turns the cyclic collector off, so only a collection frees it before the run.
        gc.collect()
        self.store.put(summary.envelope, summary)
        computed = f"HEAD (tree {head_tree[:12]}, computed and stored)"
        return dataclasses.replace(baseline, against=computed, reference=summary.obligations(), deferred=False)

    def evaluate(
        self,
        policy_root: Path,
        ledger_path: str,
        head_tree: str,
        envelope: Envelope,
        staged: bool,
        scope: frozenset[str] = frozenset(),
    ) -> ScanSummary:
        """HEAD's tree under the run's policy, with HEAD's own ledger, in a runner of its own so its
        graph can be freed before the run. A commit's baseline takes the staged thread count.

        A config error is raised again, with its problems only, from the first run of the same
        tree under the same policy: no second run, and no traceback that holds the first graph."""
        known = self.config_problems.get((policy_root, head_tree))
        if known is not None:
            raise ConfigError(known)
        ledger = self.snapshots.ledger_at(head_tree, ledger_path)
        work = Path(tempfile.mkdtemp(prefix="baseline-", dir=self.work_dir))
        # HEAD's run judges on the clock's day, as a stored summary of HEAD does.
        source = NativeGraphSource(work, self.store.stores, self.engine.policies.listings)
        runner = Runner(source, self.today, self.engine.policies)
        problems: list[str] | None = None
        try:
            run = runner.run(policy_root, self.repo, staged=staged, tree=head_tree, ledger=ledger)
        except ConfigError as error:
            problems = error.problems
        if problems is not None:
            # Raised outside the handler, so the new error does not chain the first one.
            self.config_problems[(policy_root, head_tree)] = problems
            raise ConfigError(problems)
        return summary_of(run, envelope, scope)

    def evaluate_and_store(
        self,
        policy_root: Path,
        config: Config,
        head_tree: str,
        envelope: Envelope,
        staged: bool,
        scope: frozenset[str],
    ) -> ScanSummary:
        """`evaluate`, then the summary stored under `envelope`."""
        summary = self.evaluate(policy_root, config.ledger.file, head_tree, envelope, staged, scope)
        gc.collect()  # frees HEAD's graph, as in `prepare`
        self.store.put(summary.envelope, summary)
        return summary

    def head_scan(self, policy_root: Path, scope: frozenset[str], staged: bool, ref: str = "HEAD") -> ScanSummary:
        """HEAD's tree, or `ref`'s, under the run's policy with the couplings of `scope` and the
        removal rows, from the store or from a run that is then stored: the base that a check
        judges a move and the removal records against."""
        head_tree = self.snapshots.tree_of(ref)
        wanted, config = self.engine.envelope_at(policy_root, self.repo, head_tree)
        stored = self.store.get(wanted, frozenset({"envelope", "findings", "couplings", "removals"}))
        if stored is not None and stored.covers(scope) and stored.removals is not None:
            return stored
        return self.evaluate_and_store(policy_root, config, head_tree, wanted, staged, scope)

    def head_findings(self, policy_root: Path, staged: bool) -> ScanSummary | None:
        """HEAD's findings and scan lines under the run's policy, None when there is no HEAD: only
        the findings section of the stored summary, else a run of HEAD's tree that is then stored.
        The line scope asks no more of HEAD."""
        head_tree = self.snapshots.tree_of("HEAD")
        if not head_tree:
            return None
        wanted, config = self.engine.envelope_at(policy_root, self.repo, head_tree)
        stored = self.store.get(wanted, frozenset({"line_scope"})) if self.store.stores.on("changes") else None
        if stored is None:
            stored = self.store.get(wanted, frozenset({"envelope", "findings"}))
        if stored is not None:
            return stored
        return self.evaluate_and_store(policy_root, config, head_tree, wanted, staged, frozenset())

    def attribute(self, baseline: Baseline, summary: ScanSummary) -> Attributed:
        head = summary.obligations()
        reference = head if baseline.is_self else baseline.reference
        return Attributed(attribute(head, reference), baseline.against, baseline.ref)


def offers_of_edge(labeler: NativeLabeler, at: int, spec: RuleSpec, handle: int) -> dict[int, tuple[str, bool, bool]]:
    """Per destination of edge `handle` that rule `at` judges as a row, the row's offer (empty for
    none), whether the rule keeps the row and whether its end did not resolve, for a rule with
    `offered`; empty for any other rule."""
    if spec.offered is None:
        return {}
    found = labeler.ask(labeler.answers().edge_offers, at, handle)
    return {target: (offer or "", kept, unresolved) for target, offer, kept, unresolved in found}


class RunMemo:
    """`check` of a git tree that a run already evaluated, as a lookup: the stored summary of the
    tree stands in for the run when no other input of the output differs.

    The key is the run's envelope (inputs, engine, policy, framework) and the source of its
    ledger. A staged run reads every input from its tree. A check of a working tree that holds
    HEAD's inputs (sources, declared side inputs, the ledger) runs HEAD's tree, and so has HEAD's
    key; the policy digest covers the policy files it reads from the working tree, and the ledger
    source a ledger the tree does not hold, such as an ignored one. Owners and exceptions past
    review depend on other files and on the day, so the report reads them when it renders.

    These stay live: a working tree whose inputs differ from HEAD's, `--changed`,
    `--write-ledger` and a policy with outputs (they are written from the graph). A run with an
    extractor failure, which can be transient, is never stored (`SummaryStore.put`)."""

    SECTIONS = frozenset({"envelope", "incompletes", "findings", "levels", "removals"})

    def __init__(self, snapshots: Snapshots, store: SummaryStore) -> None:
        self.snapshots = snapshots
        self.store = store

    def lookup(self, baseline: Baseline, policy_root: Path) -> ScanSummary | None:
        config = baseline.config
        if config.outputs:
            return None
        return self.read(baseline.envelope, config, policy_root, self.SECTIONS)

    def read(self, key: Envelope, config: Config, policy_root: Path, sections: frozenset[str]) -> ScanSummary | None:
        """The stored summary under `key`, holding `sections`, when it stands in for a run of its
        tree under `config` at `policy_root`: the run would read the same ledger, and no part of
        Hoglint failed in it."""
        if not key.inputs:
            return None
        summary = (
            self.store.get(key, sections | {"projection"})
            if self.store.stores.on("changes") and "findings" in sections
            else None
        )
        if summary is None:
            summary = self.store.get(key, sections)
        if summary is None or summary.ledger != LedgerFile.source_of(policy_root / config.ledger.file):
            return None
        return summary


# ── commands ──────────────────────────────────────────────────────


class Commands:
    """`today` replaces the date in output that depends on it. With `memo` off, every check runs live.
    `stores` are the run's stores, read from the environment once here and passed down."""

    def __init__(
        self,
        repo: Path,
        work_dir: Path,
        today: datetime.date | None = None,
        memo: bool = True,
    ) -> None:
        self.repo = repo
        self.work_dir = work_dir
        self.stores = RunStores.of_environment()
        self.policies = RunLoads()
        self.source: GraphSource = NativeGraphSource(work_dir, self.stores, self.policies.listings)
        # The day every run of the command judges on, read from the clock once.
        self.runner = Runner(self.source, today or datetime.date.today(), self.policies)
        self.snapshots = Snapshots(repo, work_dir, self.policies)
        self.engine = LocalEngine(stores=self.stores, policies=self.policies)
        self.summaries = SummaryStore(stores=self.stores)
        self.baselines = Baselines(self.snapshots, self.engine, self.summaries, self.runner.today)
        self.base_engines = BaseEngines(repo, work_dir, self.engine, ExtractorStore(stores=self.stores))
        self.memo = RunMemo(self.snapshots, self.summaries) if memo else None

    def refuse_another_pin(self, config: Config, policy_root: Path, tree: str = "") -> None:
        """`LockPin.refuse_another` on the judged tree's `[engine] lock`: the one `tree` holds,
        written next to its policy, else the working tree's, which `uv sync` installs from."""
        if not BaseEngines.installed():
            return
        if tree:
            lock = config.engine.lock
            listing = TreeListing.selected(self.repo, tree, [lock]) or self.policies.listings.tree(self.repo, tree)
            TreeFiles(listing).write(policy_root, [lock])
        LockPin.refuse_another(policy_root / config.engine.lock)

    def worktree_tree(self, config: Config) -> str:
        """The tree a run of the working tree reads (D40): HEAD's, when git status shows no change
        to a run input under `config`, the working tree's policy; else empty, and the run reads
        the working tree as git sees it."""
        return self.snapshots.head_tree_in_worktree(config)

    def head_ledger(self, config: Config) -> LedgerFile | None:
        """HEAD's ledger when HEAD's config has `config`'s policy, else None. A policy change can
        move lines, so its lines go to compare's growth check. The ledger file names no policy:
        two branches that each change it would conflict on the name (file.py)."""
        head = self.snapshots.ledger_at("HEAD", config.ledger.file)
        if not head.exists or self.head_policy_hash() != config.policy_hash:
            return None
        return head

    def head_policy_hash(self) -> str:
        """The policy hash of HEAD's config; empty when HEAD has no config or it does not load,
        which reads as a policy change."""
        tree = self.snapshots.tree_of("HEAD")
        if not tree:
            return ""
        _, root, _ = self.snapshots.config_of(tree)
        if not (root / CONFIG_FILE).is_file():
            return ""
        try:
            return load_config(root, root / CONFIG_FILE).policy_hash
        except ConfigError:
            return ""

    def retargets(
        self, config: Config, base_tree: str, head_tree: str, head: Graph | None = None, policy_root: Path | None = None
    ) -> Retargets:
        """What retarget admission reads (growth.py): the identities of `config`'s rules, which
        judge both scans, and the core symbols of the base tree and the head tree under this engine
        and `config`'s discovery, built only when asked. `head` is the head's graph when a run
        built it; an empty `head_tree` is the working tree. A graph the scans already built of
        either tree serves, also one they have let go of (`Runner.core_symbols_of`); a core link
        runs only when none did."""

        def resolve(tree: str) -> CoreSymbols:
            # Only the staged check has an immutable policy for both sides.
            # The caller already supplied a live graph for the edited tree when available.
            if policy_root is not None and self.stores.on("changes") and tree:
                key, _ = self.engine.envelope_at(policy_root, self.repo, tree)
                stored = self.summaries.get(key, frozenset({"declarations", "findings"}))
                if stored is not None and stored.declarations is not None:
                    return declared_symbols(stored.declarations, stored.modules)
            return self.runner.core_symbols_of(self.repo, config, tree)

        def symbols() -> tuple[CoreSymbols, CoreSymbols]:
            base = resolve(base_tree)
            return base, core_symbols(head) if head is not None else resolve(head_tree)

        identities = {rule.id: rule.identity for rule in config.rules.values() if rule.ledger}
        return Retargets(identities, symbols)

    def move_renames(
        self, head: LedgerFile | None, ledger: LedgerFile, scan: dict[LineKey, int], config: Config, tree: str
    ) -> Renames | None:
        """The module renames from HEAD to the run's tree when the ledger file or the scan adds a
        line to HEAD's ledger, so the added lines need judging; else None."""
        if head is None:
            return None
        # A shared ledger has no growth against itself and needs no second sort.
        if (head is ledger or not grown_lines(head, ledger)) and not grown_lines(head, LedgerFile(lines=scan)):
            return None
        return self.module_renames("HEAD", config, tree)

    def attribution(
        self,
        policy_root: Path,
        head: LedgerFile,
        summary: ScanSummary,
        renames: Renames,
        scope: frozenset[str],
        staged: bool,
        touched: frozenset[str],
        retargets: Retargets,
    ) -> AttributionCheck:
        """Compare's growth check of the run against HEAD, with the couplings of `scope`;
        `touched` are the paths the run's tree changes against HEAD."""
        base = self.baselines.head_scan(policy_root, scope, staged)
        # HEAD's ledger lines stand in for HEAD's scan lines, so a line is judged against the recorded debt.
        recorded = dataclasses.replace(base, lines=head.lines)
        return AttributionCheck(recorded, summary, summary, renames, touched, retargets)

    def moved_lines(
        self,
        policy_root: Path,
        head: LedgerFile | None,
        summary: ScanSummary,
        renames: Renames | None,
        staged: bool,
        run: Run | None,
        tree: str,
        config: Config,
    ) -> frozenset[LineKey]:
        """The lines of the run's scan above HEAD's ledger that only changed place, or that an
        export the change adds explains, judged as compare judges growth. Growth keys judge first.
        Only growth that is left, with a rename, needs move admission, which reads the couplings
        of the renamed modules in `run` and in HEAD's scan: a walk over every edge of both. A check
        that the memo serves has no rename. `tree` is the tree the run read, empty for the working
        tree; `config` the run's."""
        if head is None or renames is None:
            return frozenset()
        touched = frozenset(self.snapshots.changed_paths(None, tree))
        retargets = self.retargets(
            config, self.snapshots.tree_of("HEAD"), tree, run.graph if run else None, policy_root if staged else None
        )
        check = self.attribution(policy_root, head, summary, renames, frozenset(), staged, touched, retargets)
        moved = check.moved()
        grown = {line for lines in check.grown.values() for line in lines}
        if moved == grown or not renames.head_to_base or run is None:
            return moved
        scope = renames.modules()
        couplings = CouplingScan(run.result, run.graph, scope)
        scoped = dataclasses.replace(
            summary, scope=scope, couplings=couplings.counts(), witnesses=couplings.witnesses()
        )
        return self.attribution(policy_root, head, scoped, renames, scope, staged, touched, retargets).moved()

    @staticmethod
    def ledger_growth(head: LedgerFile | None, ledger: LedgerFile, moved: frozenset[LineKey]) -> list[LineChange]:
        """The rule lines the ledger file adds or raises against HEAD's ledger, under HEAD's policy,
        that did not only move: new debt recorded by hand or by a re-record, which needs a person."""
        if head is None or head is ledger:
            return []
        return [change for change in grown_lines(head, ledger) if change[0] not in moved]

    def write_ledger(
        self,
        run: Run,
        record_growth: bool,
        moved: frozenset[LineKey],
        drop_levels: bool = False,
        records: set[RecordKey] | None = None,
    ) -> int | None:
        """Writes the run's ledger over the file, and says what it added and removed. Without
        `record_growth` it refuses to add or raise a line that did not only move, and returns the
        exit code then. Without `drop_levels` it keeps the level line of a group that no longer
        passes the level, as `ledger shrink` does: a group that loses a level needs a person. It
        writes the rest, says which lines it kept, and returns 1. It writes `records`, the removal
        records the change owes (removals.py), and keeps every record the file holds: no tool drops
        one. A file with conflict markers is replaced: it is judged as HEAD's ledger would be."""
        path = self.repo / run.config.ledger.file
        before = LedgerFile.read(path)
        if before.conflicted:
            # Neither side of a conflict is a state anyone reviewed, and its hunks can be edited:
            # start from HEAD's ledger, so no line of either side is kept that this scan does not write.
            sys.stdout.write(f"{run.config.ledger.file} holds git conflict markers: judged against HEAD's ledger\n")
            before = self.snapshots.ledger_at("HEAD", run.config.ledger.file)
        grown = grown_lines(before, run.ledger)
        debt = [change for change in grown if change[0] not in moved]
        if debt and not record_growth:
            sys.stdout.write(f"not written: the scan adds {len(debt)} lines to {run.config.ledger.file}\n")
            sys.stdout.write("".join(f"  {change_row(change)}\n" for change in debt))
            sys.stdout.write(f"  {RECORD_GROWTH_WAY_OUT}\n")
            return 1
        held = [] if drop_levels else [c for c in shrunk_lines(before, run.ledger) if is_level_line(c[0])]
        kept = {record_line(key): 1 for key in (records or set()) | records_of(before.lines)}
        ledger = run.ledger
        if held or kept:
            lines = {**run.ledger.lines, **{change[0]: change[1] for change in held}, **kept}
            ledger = LedgerFile(run.ledger.schema, lines, exists=True)
        shrunk = shrunk_lines(before, ledger)
        added = sorted(set(kept) - set(before.lines))
        ledger.write(path)
        sys.stdout.write(
            f"wrote {plural(len(ledger.lines), 'line')} to {run.config.ledger.file}: "
            f"{len(grown)} added or raised, {len(shrunk)} removed or lowered, "
            f"{plural(len(added), 'removal record')} added\n"
        )
        for change in grown:
            sys.stdout.write(f"  {'moved' if change[0] in moved else 'added'}  {change_row(change)}\n")
        for key in added:
            sys.stdout.write(f"  record  {render_key(key)}\n")
        if not held:
            return None
        sys.stdout.write(
            f"kept {plural(len(held), 'level line')} of {run.config.ledger.file}: the groups no longer pass the level\n"
        )
        sys.stdout.write("".join(f"  {change_row(change)}\n" for change in held))
        sys.stdout.write(f"  {DROP_LEVELS_WAY_OUT}\n")
        return 1

    def shrink_ledger(self, drop_levels: bool = False) -> int:
        """`ledger shrink`: removes the ledger's stale lines and lowers its counts to the scan of
        the working tree. It never adds or raises a line, so it needs no person. A stale level line
        is the exception: the group loses the level, which a person decides. Without `drop_levels`
        it keeps those lines, still removes the stale finding lines, and exits 1."""
        config = load_config(self.repo, self.repo / CONFIG_FILE)
        path = self.repo / config.ledger.file
        before = LedgerFile.read(path)
        if not before.exists:
            sys.stdout.write(f"{config.ledger.file} does not exist, so there is nothing to shrink\n")
            return 0
        run = self.runner.run(self.repo, tree=self.worktree_tree(config))
        after = before.shrunk(run.result.scan, drop_levels)
        removed = shrunk_lines(before, after)
        held = []
        if not drop_levels:
            stale = shrunk_lines(before, before.shrunk(run.result.scan, drop_levels=True))
            held = [change for change in stale if is_level_line(change[0])]
        if not removed and not held:
            sys.stdout.write(f"{config.ledger.file} has no stale lines\n")
            return 0
        if removed:
            after.write(path)
            sys.stdout.write(f"removed or lowered {plural(len(removed), 'line')} of {config.ledger.file}\n")
            sys.stdout.write("".join(f"  {change_row(change)}\n" for change in removed))
        if not held:
            return 0
        sys.stdout.write(
            f"kept {plural(len(held), 'level line')} of {config.ledger.file}: the groups no longer pass the level\n"
        )
        sys.stdout.write("".join(f"  {change_row(change)}\n" for change in held))
        sys.stdout.write(f"  {DROP_LEVELS_WAY_OUT}\n")
        return 1

    def check(
        self,
        index: bool,
        write_ledger: bool,
        changed: bool,
        record_growth: bool = False,
        view: View = HOOK_VIEW,
        drop_levels: bool = False,
        base: str = "",
        lines: bool = False,
    ) -> int:
        """With `index`, the index is captured once as a git tree, and the run reads everything
        from that tree: code, policy, side inputs and the owners it prints. Without it, the run
        reads HEAD's tree when the working tree holds HEAD's inputs, else the working tree. The
        removal records and clean packages judge the run against HEAD, or against the merge base
        with `base`. With `lines` (and `index`), the view carries the commit's staged lines, and
        only what they own blocks (lines.py). A config error blocks (exit 2) when the commit stages
        a file of the config, or when its staged code gives an error HEAD's tree does not have under
        the same policy; any other config error exits 3."""
        if not index:
            config = self.policies.config(self.repo)
            self.refuse_another_pin(config, self.repo)
            tree = self.worktree_tree(config)
            return self.check_tree(
                self.repo, config, tree, False, write_ledger, changed, record_growth, view, drop_levels, base
            )
        # The hook's check: the quick check against the repository's index, which picks the full
        # check or a first run itself (hoglint/focused/check.py). The other flags need the full check.
        quick = lines and not (write_ledger or changed or record_growth or drop_levels or base)
        self.snapshots.start_tree("HEAD")
        if quick and self.stores.on("changes"):
            from hoglint.focused.index import repository_of  # noqa: PLC0415 - only the hook's check loads it

            # The quick check's index key names the clone by its git common directory: git finds
            # it while the index is written as a tree.
            self.snapshots.calls.start(("common-dir", self.repo), lambda: repository_of(self.repo))
        tree = self.snapshots.write_tree()
        if not tree:
            sys.stderr.write(f"{MERGE_CONFLICTS}\n")
            view.publish(lambda: unjudged_json("check", "merge-conflicts", [MERGE_CONFLICTS], 2, UNDECIDED))
            return 2
        head = self.snapshots.tree_of("HEAD")
        if lines:
            self.snapshots.calls.start(("staged-files", head, tree), lambda: StagedLines.files(self.repo, head, tree))
        policy_root: Path | None = None
        try:
            policy_root, policy_paths = self.snapshots.policy_of(tree, narrow=lines)
            # Through the run's cache, so the exceptions and the run inputs load it no second time.
            config = self.policies.config(policy_root)
            self.refuse_another_pin(config, policy_root, tree)
            if lines:
                files = self.staged_files(head, tree)
                view = dataclasses.replace(view, staged=StagedLines.read(self.repo, head, tree, policy_paths, files))
            if quick:
                from hoglint.focused.check import FocusedCheck  # noqa: PLC0415 - only the hook's check loads it

                return FocusedCheck(self, policy_root, config, tree, head, view, policy_paths).run()
            return self.check_tree(
                policy_root,
                config,
                tree,
                True,
                write_ledger,
                changed,
                record_growth,
                view,
                drop_levels,
                base,
                policy_paths,
            )
        except ConfigError as error:
            if not lines:
                raise
            _, _, config_paths = self.snapshots.config_of(tree)
            head_config_paths: list[str] = []
            if head:
                _, _, head_config_paths = self.snapshots.config_of(head)
            problems = error.problems
            caused: list[str] = []
            owned = self.staged_files(head, tree).owns_config_error(config_paths, head_config_paths)
            if not owned:
                caused = self.config_problems_head_lacks(policy_root, head, problems)
            return self.config_error_answer(view, problems, owned, caused)

    @staticmethod
    def config_error_answer(view: View, problems: list[str], owned: bool, caused: list[str]) -> int:
        """The line scope's answer to a config error. It is the commit's (exit 2) when the commit
        stages the config (`owned`), or when its code gives problems HEAD's tree does not
        (`caused`, then the only problems listed); else the check could not judge."""
        if owned:
            message, code, headline = staged_config_error(problems), 2, STAGED_CONFIG
        elif caused:
            problems = caused
            message = staged_config_error(caused, STAGED_CODE_CONFIG, STAGED_CODE_CONFIG_WAYS)
            code, headline = 2, STAGED_CODE_CONFIG
        else:
            listed = "".join(f"  {problem}\n" for problem in problems)
            message, code, headline = f"config error:\n{listed}{UNJUDGED_CONFIG}\n", COULD_NOT_RUN, UNJUDGED_CONFIG
        # On stderr, where every config error prints, so stdout holds only the JSON of `--json`.
        sys.stderr.write(message)
        answer = unjudged_json("check", "config", problems, code, headline)
        view.publish(lambda: answer)
        return code

    def staged_files(self, head: str, tree: str) -> StagedLines:
        """The files the commit stages (`StagedLines.files`), asked once per run."""
        return self.snapshots.calls.get(("staged-files", head, tree), lambda: StagedLines.files(self.repo, head, tree))

    def config_problems_head_lacks(self, policy_root: Path | None, head: str, problems: list[str]) -> list[str]:
        """The problems of a staged run's config error that HEAD's tree, under the same policy, does
        not give: the staged code caused them (a class that matches two kinds). HEAD's run is the
        baseline the check stored before its own run, else the config error the baseline's run of
        HEAD gave (`Baselines.evaluate` keeps it), else a run of HEAD's tree. Empty with no policy
        or no HEAD, and when HEAD gives every problem too."""
        if policy_root is None or not head:
            return []
        try:
            self.baselines.head_findings(policy_root, staged=True)
        except ConfigError as error:
            return [problem for problem in problems if problem not in error.problems]
        return list(problems)

    def staged_policy(
        self, config: Config, staged: StagedLines | None, ledger: LedgerFile, exceptions: ExceptionsFile
    ) -> StagedPolicy:
        """What the line scope's commit stages of the ledger and the exceptions file, against HEAD's.
        `ledger` and `exceptions` are the run's own, read from the staged tree. HEAD's file is read
        only when the commit stages it, so most commits read nothing here."""
        if staged is None:
            return StagedPolicy()
        head_ledger: LedgerFile | None = None
        staged_ledger: LedgerFile | None = None
        if config.ledger.file in staged.paths:
            head_ledger = self.snapshots.ledger_at("HEAD", config.ledger.file)
            staged_ledger = ledger
        head_exceptions: ExceptionsFile | None = None
        staged_exceptions: ExceptionsFile | None = None
        if config.ledger.exceptions in staged.paths:
            head_exceptions = self.snapshots.exceptions_at("HEAD", config.ledger.exceptions, config)
            staged_exceptions = exceptions
        return StagedPolicy.of(head_ledger, staged_ledger, head_exceptions, staged_exceptions)

    def check_head(
        self, config: Config, ledger: LedgerFile, tree: str, staged: StagedLines | None, policy_paths: list[str] | None
    ) -> LedgerFile | None:
        """HEAD's ledger under the staged policy. Disabling the inputs store forces a full
        HEAD read for the cold comparison. When the diff misses the entire extends
        chain, HEAD has the same policy hash. The same regular ledger blob then gives the
        same ledger. A link would give its own text at HEAD and its target in the index."""
        if (
            self.stores.on(INPUTS_STORE.name)
            and staged is not None
            and policy_paths is not None
            and staged.paths.isdisjoint(policy_paths)
            and ledger.exists
            and config.ledger.file in self.snapshots.policy_blobs.get(tree, set())
        ):
            return ledger
        return self.head_ledger(config)

    def check_tree(
        self,
        policy_root: Path,
        config: Config,
        tree: str,
        index: bool,
        write_ledger: bool,
        changed: bool,
        record_growth: bool,
        view: View,
        drop_levels: bool,
        base: str,
        policy_paths: list[str] | None = None,
        capture: Capture | None = None,
    ) -> int:
        """`check` of `tree` under the policy at `policy_root`, whose ledger and exceptions file are
        read once here: for a run of the index, they are the staged ones.

        The line scope defers HEAD's summary on a store miss: only what the commit owns can block,
        and HEAD decides that only for an unknown or a new finding it owns, a stale ledger line, or
        a staged ledger file (`StagedLines.needs_head`). Then it is computed after the staged run,
        so both graphs are held at once; else neither the attribution nor the move admission reads
        HEAD, and the report says less off the staged lines. The line scope judges no removal
        records and clean packages: `compare` does, before a push and in CI (D173). `--write-ledger`
        writes what moved and the records owed, so with it the summary is computed before the run,
        as without `--lines`.

        `capture` comes only from a quick check (hoglint/focused/check.py). A first run's capture
        records the run's link into the change store, and its `after_run` builds the index from it
        before the report. A reader (`root_reader`, `publish` off) links the run from a stored root
        and publishes nothing: a quick check's hand-off passes one."""
        files_root = self.runner.files_root(self.repo, tree, config)
        ledger = LedgerFile.read(policy_root / config.ledger.file)
        exceptions = self.policies.exceptions(policy_root)
        changes = self.staged_policy(config, view.staged, ledger, exceptions)
        # Recorded growth needs no judgment of moves.
        head = None if changed or record_growth else self.check_head(config, ledger, tree, view.staged, policy_paths)
        line_scope = view.staged is not None and not write_ledger
        judge_removals = not line_scope and any(rule.removals for rule in config.rules.values())
        if judge_removals and not changed:
            self.start_removal_reads(config, tree, base)
        # Only a staged policy is an immutable snapshot for the lifetime of the check.
        loaded = (config, exceptions) if index else None
        baseline = (
            None
            if changed
            else self.baselines.prepare(policy_root, tree, index, defer=line_scope, diff=view.staged, loaded=loaded)
        )
        if baseline is not None and self.memo is not None and not write_ledger:
            stored = self.memo.lookup(baseline, policy_root)
            renames = None if stored is None else self.move_renames(head, ledger, stored.lines, config, tree)
            # A stored summary stands in without its couplings (`RunMemo.SECTIONS`), so a rename runs live.
            if stored is not None and (renames is None or not renames.head_to_base):
                baseline = self.line_baseline(baseline, policy_root, stored, view.staged)
                moved = frozenset()
                if not baseline.deferred:
                    moved = self.moved_lines(policy_root, head, stored, renames, index, None, tree, config)
                attributed = self.baselines.attribute(baseline, stored)
                grown = self.ledger_growth(head, ledger, moved)
                removals = None
                if judge_removals:
                    removals = self.check_removals(policy_root, baseline.config, stored, ledger, tree, index, base)
                return self.report(
                    stored,
                    baseline.config,
                    policy_root,
                    files_root,
                    None,
                    attributed,
                    grown,
                    view,
                    moved,
                    removals,
                    changes,
                    baseline.deferred,
                )
        active = self.run_capture(capture, baseline)
        run = self.runner.run(
            policy_root,
            self.repo,
            staged=index,
            rewrite_ledger=write_ledger,
            config=config if index else None,
            ledger=ledger if index else None,
            tree=tree,
            files_root=files_root,
            exceptions=exceptions,
            capture=active,
        )
        summary: ScanSummary | None = None
        moved: frozenset[LineKey] = frozenset()
        removals: RemovalResult | None = None
        if baseline is not None:
            summary = summary_of(run, baseline.envelope)
            baseline = self.line_baseline(baseline, policy_root, summary, view.staged)
            if not baseline.deferred:
                renames = self.move_renames(head, ledger, run.result.scan, config, tree)
                moved = self.moved_lines(policy_root, head, summary, renames, index, run, tree, run.config)
            removals = (
                self.check_removals(policy_root, run.config, summary, ledger, tree, index, base)
                if judge_removals
                else None
            )
        if capture is not None and capture.after_run is not None:
            capture.after_run(run, summary)
        if write_ledger:
            if index:
                sys.stderr.write("--write-ledger writes the working tree file, not the index\n")
            records = removals.expected_records if removals is not None else set()
            refused = self.write_ledger(run, record_growth, moved, drop_levels, records)
            if refused is not None:
                return refused
            if removals is not None:
                removals.missing_records = []
        self.write_outputs(run)
        if baseline is None or summary is None:  # --changed: advisory, so it always exits 0
            touched = set(self.snapshots.changed_paths(None, tree if index else ""))
            touched |= {m for m, p in run.graph.modules.items() if p in touched}
            summary = summary_of(run, Envelope(), with_triples=False, touched=touched)
            self.report(summary, run.config, policy_root, files_root, touched, None, view=view)
            return 0
        # A hand-off that linked from a stored root stores no summary: later full checks and the
        # push's compare would read it as a cold run's, and a partial link is proven equal to a
        # cold one only on the model repository.
        partial_read = capture is not None and not capture.publish and capture.linked_from_root()
        if not write_ledger and not partial_read:
            self.summaries.put(summary.envelope, summary)
        attributed = self.baselines.attribute(baseline, summary)
        grown = [] if write_ledger else self.ledger_growth(head, ledger, moved)
        return self.report(
            summary,
            run.config,
            policy_root,
            files_root,
            None,
            attributed,
            grown,
            view,
            moved,
            removals,
            changes,
            baseline.deferred,
        )

    def line_baseline(
        self, baseline: Baseline, policy_root: Path, summary: ScanSummary, staged: StagedLines | None
    ) -> Baseline:
        """A deferred baseline, computed when what the line scope's commit owns needs HEAD's
        summary (`StagedLines.needs_head`); else as it is."""
        if baseline.deferred and staged is not None and staged.needs_head(summary, baseline.config.ledger.file):
            return self.baselines.resolve(baseline, policy_root)
        return baseline

    def start_removal_reads(self, config: Config, tree: str, base: str) -> None:
        """Starts in a thread the git reads `check_removals` makes after the run: the base commit,
        its renames against `tree`, its config's ledger path and that ledger. They need nothing
        of the run, so git runs while the run does."""

        def reads() -> None:
            ref = self.snapshots.merge_base(base) if base else "HEAD"
            ref_tree = self.snapshots.tree_of(ref)
            if not ref_tree:
                return
            self.snapshots.renames(ref, tree)
            self.snapshots.text_at(ref, self.ledger_path_at(ref_tree, config))

        self.snapshots.calls.start(("removal-reads", tree, base), reads)

    def check_removals(
        self,
        policy_root: Path,
        config: Config,
        summary: ScanSummary,
        ledger: LedgerFile,
        tree: str,
        staged: bool,
        base: str,
    ) -> RemovalResult | None:
        """The removal records and clean packages of a check: HEAD's tree, or the merge base with
        `base`, against the run, both under the run's engine and policy, with the records of the
        ledger the base commit's own config names and the run's ledger's. None with no rule that
        keeps removal records, or with no commit to judge against."""
        if summary.removals is None or not summary.removals.rules:
            return None
        ref = self.snapshots.merge_base(base) if base else "HEAD"
        ref_tree = self.snapshots.tree_of(ref)
        if not ref_tree:
            return None
        before = self.baselines.head_scan(policy_root, frozenset(), staged, ref)
        renames = self.module_renames(ref, config, tree)
        base_records = records_of(self.snapshots.ledger_at(ref, self.ledger_path_at(ref_tree, config)).lines)
        check = RemovalCheck(
            before.removals or RemovalScan(), summary.removals, renames, base_records, records_of(ledger.lines)
        )
        return check.result()

    def ledger_path_at(self, tree: str, config: Config) -> str:
        """The ledger file the config of `tree` names; `config`'s when the tree has no config.
        Asked once per run."""
        key = ("ledger-path", tree, config.ledger.file)
        return self.snapshots.calls.get(key, lambda: self.read_ledger_path(tree, config))

    def read_ledger_path(self, tree: str, config: Config) -> str:
        _, root, _ = self.snapshots.config_of(tree)
        if not (root / CONFIG_FILE).is_file():
            return config.ledger.file
        return load_config(root, root / CONFIG_FILE, historical=True).ledger.file

    def report(
        self,
        summary: ScanSummary,
        config: Config,
        policy_root: Path,
        files_root: RunFiles,
        touched: set[str] | None,
        attributed: Attributed | None,
        grown: list[LineChange] | None = None,
        view: View = HOOK_VIEW,
        moved: frozenset[LineKey] = frozenset(),
        removals: RemovalResult | None = None,
        changes: StagedPolicy | None = None,
        head_skipped: bool = False,
    ) -> int:
        """Prints the check report of a summary and returns its exit code. Owners are read from
        `files_root`, the run's own files. The line scope reads HEAD's scan only for a question
        that needs it (a stale ledger line, a finding off the staged lines), and never when the run
        skipped HEAD's summary (`head_skipped`); `changes` is what the commit stages of the ledger
        and the exceptions file."""
        owners = ReadTimeOwners(PolicyFiles(config).anchored(policy_root, self.repo), summary.modules, files_root)
        today = self.runner.today
        policy = Policy.of(config, CONFIG_FILE)
        staged = view.staged
        if staged is not None:
            scoped = LineReport(
                summary,
                owners,
                today,
                policy,
                view,
                attributed,
                grown or [],
                moved,
                removals,
                staged,
                lambda: self.baselines.head_findings(policy_root, staged=True),
                changes or StagedPolicy(),
                head_skipped,
            )
            view.publish(scoped.hook_json if view.hook_file else scoped.to_json, scoped.render)
            return scoped.exit_code()
        report = CheckReport(summary, owners, today, policy, view, touched, attributed, grown, moved, removals)
        view.publish(report.to_json, report.render)
        return report.exit_code()

    def write_outputs(self, run: Run) -> None:
        for output in run.config.outputs.values():
            path = run.root / output.path
            path.parent.mkdir(parents=True, exist_ok=True)
            if output.format == "tach-map":
                TachMap.of(run.graph, run.config).write(path)
                continue
            edges = [
                {"kind": e.kind, "src": e.site.path, "surface": e.surface, "targets": [str(t) for t in e.targets]}
                for e in run.graph.edges
            ]
            path.write_text(json.dumps(edges))

    def map(self, out: Path | None) -> int:
        """`map`: the dependents map in tach's JSON shape, of the tree a check would read, to stdout
        or to `out`. It reads core's import and dotted-path edges alone, so it runs no pack, rule
        or provider: the same map as an `[outputs]` table of format `tach-map`."""
        config = load_config(self.repo, self.repo / CONFIG_FILE)
        graph = self.source.build_core(self.repo, config, self.worktree_tree(config))
        text = TachMap.of(graph, config).text()
        if out is None:
            sys.stdout.write(text)
            return 0
        out.write_text(text)
        return 0

    def watched(self, level_name: str | None, out: Path | None, map_out: Path | None) -> int:
        """`watched`: per group of a level, the claim, the verdict, the watched files and their
        closure, and the group graph, as JSON (hoglint/watched.py). It runs every rule as `check`
        does and judges nothing, so it exits 0 whether groups pass or not. `map_out` also writes the dependents map of the same graph,
        the bytes `map` prints, so one process builds the graph once for both."""
        config = load_config(self.repo, self.repo / CONFIG_FILE)
        try:
            level = pick_level(config, level_name)
        except WatchedError as error:
            raise ConfigError([str(error)]) from error
        tree = self.worktree_tree(config)
        run = self.runner.run(self.repo, tree=tree)
        header = {
            "hoglint": Version.number(),
            "engine": self.engine.id,
            "policy": self.engine.envelope(run, tree).policy,
        }
        listing = self.source.listing_of(self.repo, tree)
        tach = TachMap.of(run.graph, run.config)
        # The closure and the group graph read what runs; the map stays tach's.
        pairs = list(tach.runtime_pairs())
        status = WorktreeStatus.of(self.repo).entries
        gone = [entry.path for entry in status if not entry.untracked and entry.path not in listing.modes]
        answer = watched_answer(run.config, run.result, level, listing, pairs, header, gone)
        watched = {path for group in answer.data["groups"].values() for path in group["watched"]}
        stamp = Stamper(self.repo, listing, status, watched | answer.deleted_watched).stamp(header["policy"])
        answer.data.update(stamp.fields())
        if stamp.unreadable:
            answer.data["complete"] = False
            answer.data["problems"].extend(stamp.problems())
        text = answer.text()
        if map_out is not None:
            map_out.write_text(TachMap.text_of(tach.pairs()))
        if out is None:
            sys.stdout.write(text)
        else:
            out.write_text(text)
        return 0

    def explain(self, target: str) -> int:
        """A rule's page by its name (D113), with no run; else the labels of a path or module, or
        why an edge was selected."""
        config = load_config(self.repo, self.repo / CONFIG_FILE)
        rule = config.rules.get(target)
        if rule is not None:
            sys.stdout.write(RulePage(rule, config).render())
            return 0
        run = self.runner.run(self.repo)
        if target.startswith("edge:"):
            return self.explain_edge(run, target.removeprefix("edge:"))
        labeler = run.result.labeler
        module = labeler.path_to_module.get(target, target)
        if module not in run.graph.modules:
            sys.stderr.write(f"{target}: not a module or path hoglint knows\n")
            return 2
        sys.stdout.write(f"module   {module}\n")
        for name, value, source in labeler.explain(module):
            sys.stdout.write(f"{name:8} {value:30} <- {source}\n")
        for finding in run.result.findings():
            if module in finding.subjects:
                sys.stdout.write(f"finding  [{finding.status.value}] {finding_line(finding)}\n")
        return 0

    def explain_edge(self, run: Run, run_id: str) -> int:
        """Each rule over edges that sees the edge, and per destination the truth of each of its
        selectors, as the evaluator reads them."""
        labeler = run.result.labeler
        if not isinstance(labeler, NativeLabeler) or labeler.context is None:
            raise EngineError("explain edge: needs a run of the native evaluator")
        ordinals = labeler.index.ordinals
        edge = next((e for e in run.graph.edges if e.run_id(ordinals.get(e.handle, 0)) == run_id), None)
        if edge is None:
            sys.stderr.write(f"no edge with id {run_id}\n")
            return 2
        sys.stdout.write(
            f"edge     {edge.kind} {edge.site.path}:{edge.site.line} {edge.surface} -> {[str(t) for t in edge.targets]}\n"
        )
        sys.stdout.write(
            f"         resolution={edge.resolution.value} contexts={sorted(c.value for c in edge.contexts)}\n"
        )
        for at, spec in enumerate(run.config.rules.values()):
            if not issubclass(primitive_of(spec), EdgeRule):
                continue
            found = labeler.ask(labeler.answers().explain_edge, at, edge.handle)
            offers = offers_of_edge(labeler, at, spec, edge.handle)
            written = dict(spec.written)
            for place, (dst_symbol, dst_module, truths) in enumerate(found or ()):
                parts = [
                    f"{name.rstrip('_')}: {getattr(spec, name).source} -> {truth}{policy_note(written, name)}"
                    for name, truth in truths
                ]
                if place in offers:
                    offer, kept, unresolved = offers[place]
                    why = f"the row's offer is {offer or 'none'}"
                    if unresolved and spec.offered:
                        # The filter keeps it for that, not for its offer.
                        why = "the row's offer is unknown (its edge resolves to nothing)"
                    parts.append(
                        f"offered = {str(spec.offered).lower()}: {why}, so it is {'kept' if kept else 'dropped'}"
                    )
                sys.stdout.write(f"rule     {spec.id} (endpoint {spec.endpoint}, {dst_symbol or dst_module})\n")
                sys.stdout.write("".join(f"           {part}\n" for part in parts))
        for finding in run.result.findings():
            if edge in finding.witnesses:
                sys.stdout.write(f"finding  [{finding.status.value}] {finding.rule} {' '.join(finding.identity)}\n")
        return 0

    def query(self, by: str, as_json: bool = False) -> int:
        summary, config, files_root = self.current_summary()
        owners = ReadTimeOwners(config, summary.modules, files_root) if by == "owners" else None
        # The package label of each row's source module, as the scan labelled it for growth keys.
        packages = summary.labels.get("package")
        if by == "package" and packages is None:
            raise EngineError(
                "query --by package: the scan keeps no package labels; no group role or growth key reads `package`"
            )
        counts: dict[str, Counter[tuple[str, str]]] = {}
        for status, rule, owner, target, source in summary.findings.open_rows(source_columns(config.rules.values())):
            if owners is not None:
                keys = owners.of_module(owner) or ("(no owner)",)
            elif packages is not None and by == "package":
                if source and source not in packages:
                    raise EngineError(f"query --by package: the scan keeps no package label of {source}")
                keys = (packages.get(source) or "(no package)",)
            else:
                keys = (target,)
            label = status.value
            if status is FindingStatus.NEW and rule in summary.advisory:
                label = ADVISORY_STATUS
            for key in keys:
                counts.setdefault(key, Counter())[(label, rule)] += 1
        if as_json:
            groups = []
            for key in sorted(counts):
                by_status: dict[str, dict[str, int]] = {}
                for (status, rule), count in sorted(counts[key].items()):
                    by_status.setdefault(status, {})[rule] = count
                groups.append({"key": key, "counts": by_status})
            out = {"format": FORMAT, "command": "query", "by": by, "groups": groups}
            sys.stdout.write(json.dumps(out) + "\n")
            return 0
        for key in sorted(counts, key=lambda k: (-sum(counts[k].values()), k)):
            total = sum(counts[key].values())
            detail = ", ".join(f"{status}:{rule} {count}" for (status, rule), count in counts[key].most_common())
            sys.stdout.write(f"{key}  {total}  ({detail})\n")
        return 0

    def current_summary(self) -> tuple[ScanSummary, Config, RunFiles]:
        """The summary of the working tree and the root of its files: the stored summary of
        HEAD's tree when the working tree holds HEAD's inputs, else a run of that tree, which is
        stored, or of the working tree, which is not."""
        tree = self.worktree_tree(load_config(self.repo, self.repo / CONFIG_FILE))
        key, config = self.engine.envelope_at(self.repo, self.repo, tree)
        stored = self.summaries.get(key, frozenset({"envelope", "findings"}))
        if stored is not None:
            return stored, config, self.runner.files_root(self.repo, tree, config)
        run = self.runner.run(self.repo, tree=tree)
        summary = summary_of(run, self.engine.envelope(run, tree))
        self.summaries.put(summary.envelope, summary)
        return summary, run.config, run.files_root or DirectoryFiles(run.root)

    def explain_config(self) -> int:
        config = load_config(self.repo, self.repo / CONFIG_FILE)
        sys.stdout.write(ConfigExplainer(config).render())
        return 0

    # ── compare ──

    def compare(self, ref: str, view: View = HOOK_VIEW, current_engine: bool = False, head_rev: str = "") -> int:
        """`current_engine`: the base runs under this engine, not the one it pins
        (`--base-engine current`). `head_rev`: the head is that commit's tree, code and policy, as
        `check --index` reads the index's tree; else the working tree, or HEAD's tree when the
        working tree holds HEAD's inputs."""
        self.base_engines.current = current_engine
        head_commit = self.snapshots.commit_of(head_rev) if head_rev else ""
        base_sha = self.snapshots.merge_base(ref, head_commit or "HEAD")
        base = CompareBase(self.snapshots, base_sha, self.snapshots.tree_of(base_sha))
        if head_commit:
            head_tree = self.snapshots.tree_of(head_commit)
            policy_root, _ = self.snapshots.policy_of(head_tree)
        else:
            policy_root = self.repo
            head_tree = self.worktree_tree(load_config(self.repo, self.repo / CONFIG_FILE))
        head_key, head_config = self.engine.envelope_at(policy_root, self.repo, head_tree)
        self.refuse_another_pin(head_config, policy_root, head_tree if head_commit else "")
        renames = self.module_renames(base_sha, head_config, head_commit)
        head = self.compare_head(policy_root, head_tree, head_key, head_config, renames)
        scans = Scans(head=head.summary)
        base_config = base.config
        base_exceptions = ExceptionsFile()
        same_policy = False
        if base_config is not None:
            base_exceptions, base_policy = self.base_policy(base, base_config)
            same_policy = base_policy == scans.head.envelope.policy
            try:
                scans.base, scans.head_base, scans.base_source, scans.base_from_store = self.base_scans(
                    base, base_config, base_policy, head_tree, head, same_policy
                )
                if scans.base is None:
                    scans.base_failure = self.base_engines.unscanned(base.engine_root(self.base_engines), base_config)
            except EngineError as error:
                scans.fail_base_engine(str(error))
            scans.drop_incomplete_base()
        base_head: RunResult | None = None
        same_engine = scans.base is not None and scans.base.envelope.engine == scans.head.envelope.engine
        if not same_engine or not same_policy:
            # Head engine and policy on base code: the reference when no base scan exists, the
            # evidence that labels each policy change, and what tells exposed unknowns apart.
            scans.base_head, base_head = self.base_head_scan(base, head, policy_root)
        if head_commit:
            touched_paths = set(self.snapshots.paths_between(base_sha, head_commit))
        else:
            touched_paths = set(self.snapshots.changed_paths(base_sha))
        touched = {module for module, path in head.summary.modules.items() if path in touched_paths}
        base_files = PolicyFiles(base_config).digests(base.policy) if base_config is not None else {}
        # The base's own ledger file: a change that moves the ledger must not leave its records behind.
        if base_config is not None:
            base_ledger = LedgerFile.read(base.policy / base_config.ledger.file)
        else:
            base_ledger = LedgerFile.read(base.checkout() / head.config.ledger.file)
        report: CompareReport = Comparer(
            scans,
            base_ledger,
            head.ledger,
            RawPolicy(base_config.expanded if base_config is not None else {}, base_exceptions.raw, base_files),
            RawPolicy(head.config.expanded, head.exceptions.raw, PolicyFiles(head.config).digests(policy_root)),
            touched,
            renames,
            frozenset(touched_paths),
            self.retargets(base_config, base.tree, head_tree) if base_config is not None else None,
        ).report()
        report.unwatched = self.unwatched(head.config, head.result, head_tree, base, base_head, policy_root)
        report.head_source = head.source
        report.head_from_store = head.from_store
        owners = ReadTimeOwners(
            PolicyFiles(head.config).anchored(policy_root, self.repo), scans.head.modules, head.files_root
        )
        reference = scans.base_head if scans.base_head is not None else scans.base
        if scans.head.removals is not None and scans.head.removals.rules and reference is not None:
            # Base code and head code under the head's engine and policy: base_head, or the base
            # scan when the base ran this engine and policy.
            report.removals = RemovalCheck(
                reference.removals or RemovalScan(),
                scans.head.removals,
                renames,
                records_of(base_ledger.lines),
                records_of(head.ledger.lines),
            ).result()
            report.removals_rerun = f"hoglint check --write-ledger --base {ref}"
            report.new_crossings = rows_by_target(report.removals.new_rows, owners.of_module)
        base_scan = scans.base if scans.base is not None else scans.base_head
        report.new_limits = new_limit_sites(base_scan.limits if base_scan is not None else [], scans.head.limits)
        today = self.runner.today
        policy = Policy.of(head.config, CONFIG_FILE)
        attributed = Attributed(report.labels, "the base")
        rerun = f"hoglint compare --base {ref}" + (f" --head {head_rev}" if head_rev else "")
        head_view = dataclasses.replace(view, rerun=rerun, origin=False)
        code = report.exit_code(scans.head.failed(), scans.head.blocks())
        if report.base_note:
            sys.stderr.write(f"{report.base_note}\n")
        check = CheckReport(scans.head, owners, today, policy, head_view, attributed=attributed, moved=report.moved)
        origin = check.unread_modules()
        report.origin = origin["text"] if origin is not None else ""

        def text() -> str:
            return (report.render_all() if view.all else report.render(code, head_view.rerun)) + check.render()

        view.publish(lambda: report.to_json(code, check.to_json()), text)
        return code

    def compare_head(
        self, policy_root: Path, tree: str, key: Envelope, config: Config, renames: Renames
    ) -> CompareHead:
        """The head of a comparison: the summary a check stored for its tree when it stands in for
        a run (`RunMemo.read`), its couplings serve the renames and it lists group edges; else a
        run, whose summary is stored. A level a group claims needs the run's result (`unwatched`),
        so it always runs.

        The run links cold, never from a stored root (`root_reader`): its summary answers the
        push, and a partial link is proven equal to a cold one only on the model repository."""
        files_root = self.runner.files_root(self.repo, tree, config)
        ledger = LedgerFile.read(policy_root / config.ledger.file)
        exceptions = read_exceptions(policy_root / config.ledger.exceptions, config)
        claimed = claimed_level(config) is not None
        if self.memo is not None and not claimed:
            stored = self.memo.read(key, config, policy_root, ALL_SECTIONS)
            if stored is not None and stored.covers(renames.modules(), triples=True):
                source = f"the stored summary {key.key()}"
                return CompareHead(config, ledger, exceptions, files_root, stored, from_store=True, source=source)
        run = self.runner.run(
            policy_root, self.repo, tree=tree, ledger=ledger, files_root=files_root, exceptions=exceptions, alone=True
        )
        summary = summary_of(run, key, renames.modules())
        self.summaries.put(summary.envelope, summary)
        result = run.result if claimed else None
        return CompareHead(run.config, ledger, exceptions, files_root, summary, from_store=False, result=result)

    @staticmethod
    def run_capture(capture: Capture | None, baseline: Baseline | None) -> Capture | None:
        """The capture of `check_tree`'s run, keyed by the run's envelope: a first run's, which
        records, or a reader's, which links from a stored root and publishes nothing, so it needs
        a baseline. The root a first run publishes carries the same key, and so does the root a
        later run links its changed files against (`partial`)."""
        if capture is None or (baseline is None and not capture.publish):
            return None
        capture.envelope = baseline.envelope if baseline is not None else None
        return capture

    def root_reader(self, tree: str) -> Capture | None:
        """A capture that links `tree` from the nearest stored root within reach (`partial`) and
        publishes nothing; None when the change store is off or was never written, so a machine
        with no quick check never opens it. Only a quick check's hand-off takes one
        (hoglint/focused/check.py); `check_tree` sets its envelope from the baseline."""
        if not self.source.stores.on("changes") or not change_store().exists():
            return None
        from hoglint.native.changes import Capture  # noqa: PLC0415 - only with a change store

        return Capture(tree, work=zero_work(), publish=False)

    def base_head_scan(
        self, base: CompareBase, head: CompareHead, policy_root: Path
    ) -> tuple[ScanSummary, RunResult | None]:
        """Base code under the head's engine and policy, with no ledger and no exceptions: the
        stored summary under its key, else a run of a checkout of the base, which is then stored.
        The key is the base tree's inputs under the head's patterns, marked (BASE_UNDER_HEAD), and
        the head's engine, policy and framework. The run's result comes back when it ran and a
        level a group claims reads it (`unwatched`), else None: it holds the run's graph."""
        head_key = head.summary.envelope
        inputs = self.engine.inputs(self.repo, base.tree, head.config)
        marked = short_digest((BASE_UNDER_HEAD, inputs)) if inputs else ""
        key = Envelope(marked, self.engine.id, head_key.policy, head_key.framework)
        stored = self.summaries.get(key)
        if stored is not None:
            return stored, None
        graph, result = self.runner.evaluate(head.config, base.checkout(), policy_root, alone=True)
        summary = ScanSummary.from_run(result, graph, key, roots=(policy_root, base.checkout()))
        self.summaries.put(key, summary)
        if claimed_level(head.config) is None:
            return summary, None
        return summary, result

    def unwatched(
        self,
        config: Config,
        result: RunResult | None,
        head_tree: str,
        base: CompareBase,
        base_head: RunResult | None,
        policy_root: Path,
    ) -> list[tuple[str, str, str]]:
        """The files that stop being watched from the base to the head, both read under the head's
        policy, so the rows come from code changes: what `hoglint watched` derives at each side.
        None without a level that a group claims. `result` is the head's run, which a claimed
        level needs."""
        level = claimed_level(config)
        if level is None:
            return []
        if result is None:
            raise EngineError("the files a claimed level stops watching need a run of the head")
        if base_head is None:
            _, base_head = self.runner.evaluate(config, base.checkout(), policy_root, alone=True)
        head_tracked = self.source.listing_of(self.repo, head_tree).paths
        base_tracked = self.source.listing_of(self.repo, base.tree).paths
        before = WatchedSets(config, base_head, level, base_tracked).build()
        after = WatchedSets(config, result, level, head_tracked).build()
        return stopped_watching(before, after, set(head_tracked))

    def module_renames(self, ref: str, config: Config, tree: str = "") -> Renames:
        """The modules `tree`, else the working tree, renames against `ref`."""
        roots = list(as_tuple(config.discovery.get("source_roots", ["."])))
        moved = [
            (old, new) for old, new in self.snapshots.renames(ref, tree) if old.endswith(".py") and new.endswith(".py")
        ]
        native = bridge.load()
        olds = native.module_names(roots, [old for old, _ in moved])
        news = native.module_names(roots, [new for _, new in moved])
        return Renames(dict(zip(news, olds, strict=True)))

    def stored(self, key: Envelope, scope: frozenset[str], triples: bool = False) -> ScanSummary | None:
        """The stored summary for `key` when its couplings and triples serve this comparison."""
        summary = self.summaries.get(key)
        return summary if summary is not None and summary.covers(scope, triples) else None

    @staticmethod
    def base_policy(base: CompareBase, config: Config) -> tuple[ExceptionsFile, str]:
        """The base's exceptions file and its policy digest, as the base's key names it."""
        exceptions = read_exceptions(base.policy / config.ledger.exceptions, config)
        return exceptions, policy_digest(config, exceptions.raw, exceptions.problems, base.policy)

    def base_key(self, base: CompareBase, config: Config, policy: str, engine: BaseEngine, framework: str) -> Envelope:
        """The key of the base scan: base code under the base engine and the base policy, with the
        head's framework. `compare` reads it before it scans the base; `hook warm` stores the
        summary under it (`warm_base`)."""
        return Envelope(self.engine.inputs(self.repo, base.tree, config), engine.id, policy, framework)

    def note_project_python(self) -> None:
        """Gives the lookup of the project's Python the head config's `[discovery] python`, for a
        command whose config loads are all a commit's (`historical`), which name none. Not in an
        engine another one started: that one handed the project's Python on, and its repo may be
        a base checkout."""
        if ProjectLookup.handed_on() or not (self.repo / CONFIG_FILE).is_file():
            return
        load_config(self.repo, self.repo / CONFIG_FILE)

    def warm_base(self, base_sha: str, out: Path) -> int:
        """`hook warm`'s child: stores the base summary that `compare --base <base_sha>` reads
        before it scans the base, and writes {"outcome": "stored" or "warmed", "base_engine": id}
        to `out`. The key is `base_scans`' (`base_key`): the base code under the engine the base
        pins and the base policy, with the framework of the base config, which a pushed commit
        that keeps the config shares. A miss scans the base the way `base_scans` does
        (`scan_base`), through the pinned engine when the base pins another version. The rename
        scope is empty, as a branch that renames no module reads it; a branch that renames modules
        scans the base at push. Raises EngineError when the base has no config, its engine cannot
        run, or the store holds no summary after the scan."""
        self.note_project_python()
        self.base_engines.current = os.environ.get(BASE_ENGINE_ENV, BASE_ENGINE_PINNED) == BASE_ENGINE_CURRENT
        base = CompareBase(self.snapshots, base_sha, self.snapshots.tree_of(base_sha))
        if base.config is None:
            raise EngineError(f"the merge base {base_sha[:12]} has no {CONFIG_FILE}, so it has no summary to store")
        engine = self.base_engines.of(base.engine_root(self.base_engines), base.config)
        if engine is None:
            raise EngineError(self.base_engines.unscanned(base.engine_root(self.base_engines), base.config))
        _, policy = self.base_policy(base, base.config)
        key = self.base_key(base, base.config, policy, engine, self.engine.framework(base.config))
        outcome = "stored"
        if not self.base_stored(key):
            self.scan_base(base, engine, key, frozenset())
            if not self.base_stored(key):
                raise EngineError(f"the base scan ran, but the store holds no summary {key.key()}")
            outcome = "warmed"
        out.write_text(json.dumps({"outcome": outcome, "base_engine": engine.id}), encoding="utf-8")
        return 0

    def base_stored(self, key: Envelope) -> bool:
        """Whether the store holds the base summary `key` names, with the group edges compare
        lists, for the empty rename scope. It reads the summary's envelope section, which holds
        the scope and whether it lists triples, and the incompletes every read takes; a section
        compare reads besides that went bad costs the push a scan, never a wrong answer."""
        found = self.summaries.get(key, frozenset({"envelope"}))
        return found is not None and found.covers(frozenset(), triples=True)

    def scan_base(self, base: CompareBase, engine: BaseEngine, key: Envelope, scope: frozenset[str]) -> ScanSummary:
        """Scans the base code under its engine and stores the summary: in this process when the
        engine is this one, else in the base engine's own process. Both read the base checkout."""
        if engine.in_process:
            run = self.runner.run(base.checkout(), tree=base.tree, historical=True, alone=True)
            summary = summary_of(run, key, scope)
        else:
            summary = self.base_engines.scan(engine, base.checkout(), base.checkout(), base.tree, scope)
        self.summaries.put(summary.envelope, summary)
        return summary

    def warm_head(self, head_rev: str, out: Path, lookup_only: bool = False) -> int:
        """`hook warm`'s second child: stores the head summary that `compare --head <head_rev>`
        reads before it runs the head, and writes {"outcome": "stored" or "warmed"} to `out`. With
        `lookup_only` it runs nothing on a miss and writes {"outcome": "missing"}, so the warm takes
        a scan slot only for a head it has to run. The
        key is compare's: the commit's tree under the policy the commit holds and this engine
        (`envelope_at`). It checks the store as `warm_base` does, reading the envelope section and
        the incompletes only, with the ledger compare would read (`RunMemo.read`). A miss runs the
        head the way compare does (`compare_head`), which stores it. The rename scope is empty, as
        for the base: a branch that renames modules runs its head at push. Raises EngineError when
        compare never reads a stored head (a level a group claims), when the commit pins another
        engine, which compare refuses, or when the store holds no summary after the run."""
        head_commit = self.snapshots.commit_of(head_rev)
        head_tree = self.snapshots.tree_of(head_commit)
        policy_root, _ = self.snapshots.policy_of(head_tree)
        key, config = self.engine.envelope_at(policy_root, self.repo, head_tree)
        self.refuse_another_pin(config, policy_root, head_tree)
        memo = self.memo
        if memo is None or claimed_level(config) is not None:
            raise EngineError(
                f"compare runs the head of {head_rev} on every push: its config has a level a group claims"
            )
        outcome = "stored"
        if not self.head_stored(memo, key, config, policy_root):
            if lookup_only:
                out.write_text(json.dumps({"outcome": "missing"}), encoding="utf-8")
                return 0
            self.compare_head(policy_root, head_tree, key, config, Renames({}))
            if not self.head_stored(memo, key, config, policy_root):
                raise EngineError(f"the head run ran, but the store holds no summary {key.key()}")
            outcome = "warmed"
        out.write_text(json.dumps({"outcome": outcome}), encoding="utf-8")
        return 0

    @staticmethod
    def head_stored(memo: RunMemo, key: Envelope, config: Config, policy_root: Path) -> bool:
        """Whether the store holds the head summary `key` names, as `compare_head` reads it for the
        empty rename scope: the same ledger, no extractor failure, the group edges compare lists."""
        found = memo.read(key, config, policy_root, frozenset({"envelope"}))
        return found is not None and found.covers(frozenset(), triples=True)

    def base_scans(
        self,
        base: CompareBase,
        base_config: Config,
        base_policy: str,
        head_tree: str,
        head: CompareHead,
        same_policy: bool,
    ) -> tuple[ScanSummary | None, ScanSummary | None, str, bool | None]:
        """Base code and head code, both under the base engine and the base policy; (None, None)
        when the base predates hoglint, where the base summary came from, and whether a stored
        summary stood in for the base scan (None when there is no base scan). Raises EngineError
        when the base engine cannot run. `head_tree` is HEAD's tree when the working tree holds
        HEAD's inputs, else empty. Keys name inputs under the base policy's patterns.

        The base engine runs in this process when it is this engine, else in its own process: the
        base's own sources, or the runner of the version the base pins. A stored summary with the
        exact key and the needed couplings replaces either scan; head code has a key only when the
        working tree holds HEAD's inputs, and is then read from HEAD's tree. When the engine and
        the policy did not change, the head scan already is head code under the base policy.

        Head code goes first. A policy change that keeps every input of the graph
        (`GraphSource.key`) reads the head run's graph there, and the base scan's link lets go of
        every graph it does not read (`Runner.run`'s `alone`). When head code under the base policy
        has the base scan's key, head code is base code: its summary is the base, and whether a
        stored summary stood in is that summary's own provenance.
        """
        engine = self.base_engines.of(base.engine_root(self.base_engines), base_config)
        if engine is None:
            return None, None, "", None
        scope = head.summary.scope
        base_key = self.base_key(base, base_config, base_policy, engine, head.summary.envelope.framework)
        found = self.summaries.get(base_key)
        base_scan = found if found is not None and found.covers(scope, triples=True) else None
        head_base, head_base_stored = head.summary, head.from_store
        if not same_policy or not engine.in_process:
            head_base, head_base_stored = self.head_under_base(
                base, base_config, base_policy, head_tree, head.summary, engine
            )
        if base_scan is not None:
            return base_scan, head_base, f"the stored summary {base_key.key()}", True
        if head_base.envelope == base_key and head_base.covers(scope, triples=True):
            source = f"head code is base code ({base_key.key()}), so its summary stands in for the base scan"
            return head_base, head_base, source, head_base_stored
        if found is not None:
            lacks = "this rename's couplings" if not found.covers(scope) else "the group edges compare lists"
            source = f"the stored summary {base_key.key()} lacks {lacks}, so the full base scan ran"
        else:
            missing = "no CI summary was found" if os.environ.get("CI") else "no stored summary was found"
            source = f"{missing} for {base_key.key()}, so the full base scan ran"
        return self.scan_base(base, engine, base_key, scope), head_base, source, False

    def head_under_base(
        self,
        base: CompareBase,
        base_config: Config,
        base_policy: str,
        head_tree: str,
        head: ScanSummary,
        engine: BaseEngine,
    ) -> tuple[ScanSummary, bool]:
        """Head code under the base engine and the base policy (`base_scans`), and whether a stored
        summary stood in: the stored summary with the head's rename couplings, else a scan, which
        is then stored."""
        scope = head.scope
        key = Envelope(
            self.engine.inputs(self.repo, head_tree, base_config), engine.id, base_policy, head.envelope.framework
        )
        stored = self.stored(key, scope)
        if stored is not None:
            return stored, True
        if engine.in_process:
            run = self.runner.run(base.checkout(), code_root=self.repo, tree=head_tree, historical=True, alone=True)
            summary = summary_of(run, key, scope)
        else:
            summary = self.base_engines.scan(engine, base.checkout(), self.repo, head_tree, scope)
        self.summaries.put(summary.envelope, summary)
        return summary, False

    def scan(self, code_root: Path, out: Path, tree: str, scope_file: Path | None) -> int:
        """One summary of code under this repo's policy and this engine: what a newer engine asks
        of a base engine (see `BaseEngines.scan`). `tree` is the code's git tree id, if it is one;
        then the run reads the code and its side inputs from that tree, through `code_root`'s git."""
        self.note_project_python()
        scope = frozenset(json.loads(scope_file.read_text())) if scope_file is not None else frozenset()
        run = self.runner.run(self.repo, code_root=code_root, tree=tree, historical=True)
        summary_of(run, self.engine.envelope(run, tree), scope).write(out)
        return 0

    # ── the summary cache, for CI steps ──

    def summary(self, action: str, ref: str, file: Path | None) -> int:
        """`key` prints the cache key of the commit's tree under the engine and policy that commit
        holds; `export` writes that summary to a file, from the store or from a run; `import` puts
        a summary file into the store under its own envelope. A file that does not read, or whose
        run had an extractor failure (the store never holds one), is a miss."""
        if action == "import":
            if file is None:
                raise EngineError("summary import needs --file")
            try:
                summary = ScanSummary.read(file)
            except ProtocolError as error:
                sys.stderr.write(f"summary not imported: {error}\n")
                return 0
            if summary.extractor_failed:
                sys.stderr.write("summary not imported: a part of hoglint failed in the run that wrote it\n")
                return 0
            self.summaries.put(summary.envelope, summary)
            sys.stdout.write(f"{summary.envelope.key()}\n")
            return 0
        self.note_project_python()
        key, root, tree = self.commit_key(ref)
        if action == "export":
            if file is None:
                raise EngineError("summary export needs --file")
            summary = self.summaries.get(key) or self.summarize(key, root, tree)
            summary.write(file)
        sys.stdout.write(f"{key.key()}\n")
        return 0

    def commit_key(self, ref: str) -> tuple[Envelope, Path, str]:
        """The key of a commit's summary, a root that holds the commit's files (the repo when it
        is a clean checkout of that commit, else a checkout of it), and the commit's tree."""
        tree = self.snapshots.tree_of(ref)
        if not tree:
            raise EngineError(f"{ref} names no commit")
        root = self.repo if tree == self.snapshots.tree_of("HEAD") and self.snapshots.clean() else None
        root = root or self.snapshots.commit(ref)
        key, config = self.engine.envelope_at(root, self.repo, tree, historical=True)
        engine_id = self.base_engines.id_of(root, config)
        if engine_id is None:
            raise EngineError(f"{ref} has no hoglint engine")
        return dataclasses.replace(key, engine=engine_id), root, tree

    def summarize(self, key: Envelope, root: Path, tree: str) -> ScanSummary:
        engine = self.base_engines.of(root, load_config(root, root / CONFIG_FILE, historical=True))
        if engine is None:
            raise EngineError("the commit has no hoglint engine")
        if engine.in_process:
            run = self.runner.run(root, tree=tree, historical=True)
            summary = summary_of(run, key)
        else:
            summary = self.base_engines.scan(engine, root, root, tree, frozenset())
        self.summaries.put(summary.envelope, summary)
        return summary


def engine_name(value: str) -> str:
    """`--engine native` is the one engine: a newer `compare` passes it to an older base's scan.
    Any other name is refused."""
    if value != ENGINE_NATIVE:
        raise argparse.ArgumentTypeError(f"there is one engine, native; the {value} engine is gone")
    return value


def add_view_arguments(command: argparse.ArgumentParser) -> None:
    command.add_argument("--all", action="store_true", help="print every row: each finding, advisory row and unknown")
    command.add_argument("--rule", default="", help="print the rows of one rule")
    command.add_argument(
        "--json",
        action="store_true",
        help=f"print one JSON object (format {FORMAT}, or {LINE_SCOPE_FORMAT} for `check --lines`) instead of the text: "
        "the verdict, every row and problem, none cut, with the same exit code. `hoglint help json` describes its keys",
    )
    command.add_argument(
        "--json-out",
        type=Path,
        metavar="PATH",
        help="also write JSON (the hook projection with --lines) to this file, and print the text as usual; the exit "
        "code is the same. A file that cannot be written costs one line on stderr, never the verdict",
    )


def program_name() -> str:
    """The command a reader runs for a hint: `hoglint` when it is on PATH, else the path this
    process was started by, such as a virtual environment's script that a hook found."""
    if shutil.which("hoglint") is not None:
        return "hoglint"
    started = Path(sys.argv[0])
    if started.name == "hoglint" and started.is_file():
        return str(started)
    return "hoglint"


def view_of(args: argparse.Namespace, rerun: str) -> View:
    """The rows a report prints; `rerun` is the command, which the output names for more rows.
    Only the hook's line scope (`--lines`) names the command that ran in its hints."""
    if getattr(args, "index", False):
        rerun += " --index"
    program = program_name() if getattr(args, "lines", False) else "hoglint"
    return View(
        hook_file=bool(getattr(args, "lines", False) and args.json_out),
        rerun=rerun,
        all=args.all,
        rule=args.rule,
        program=program,
        json=args.json,
        json_out=args.json_out,
    )


def refuse_flag_conflicts(commands: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """`check --lines` is the hook's mode: it reads the index and prints its own view. `--json`
    and `--json-out` report on every rule, so they take no `--rule`, and a JSON check judges: it writes
    no ledger and is not the advisory `--changed`. `--json` prints the object where `--json-out`
    prints the text, so a run takes one of them."""
    if args.command not in ("check", "compare"):
        return
    if args.json and args.json_out is not None:
        commands.error("--json and --json-out: pick one. --json-out writes the JSON to a file and prints the text")
    as_json = args.json or args.json_out is not None
    if as_json and (args.rule or getattr(args, "write_ledger", False) or getattr(args, "changed", False)):
        commands.error("--json and --json-out take none of --rule, --write-ledger and --changed")
    if args.command != "check" or not args.lines:
        return
    if args.index and not (args.write_ledger or args.changed or args.all or args.rule):
        return
    commands.error("--lines needs --index, and takes none of --write-ledger, --changed, --all and --rule")


def parser() -> argparse.ArgumentParser:
    """Each subcommand sets `handler`, a function of (Commands, parsed args) that returns the exit code."""
    main = argparse.ArgumentParser(
        prog="hoglint", description="Boundary linter: facts, edges, rules and a generated ledger."
    )
    main.add_argument("--version", action=Version, nargs=0, help="print the version and exit")
    main.add_argument("--repo", type=Path, default=Path.cwd(), help="repo root that holds hoglint.toml")
    main.add_argument(
        "--engine", type=engine_name, default=ENGINE_NATIVE, help="native, the one engine; a base scan is passed it"
    )
    sub = main.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check", help="run every rule; exit 0 clean, 1 violations, 2 blocking incomplete")
    check.add_argument("--index", action="store_true", help="check the staged snapshot (git index), config included")
    check.add_argument("--write-ledger", action="store_true", help="rewrite the ledger from the current scan")
    check.add_argument(
        "--record-growth",
        action="store_true",
        help="with --write-ledger, also add and raise lines: new debt, which needs a person",
    )
    check.add_argument(
        "--changed", action="store_true", help="advisory: only what the touched files show; always exits 0"
    )
    check.add_argument(
        "--lines",
        action="store_true",
        help="with --index, the hook's line scope: only a row on a line the commit stages, or a problem the "
        "commit causes, blocks; the rest is counted for CI",
    )
    check.add_argument(
        "--drop-levels",
        action="store_true",
        help="with --write-ledger, a person's switch: also drop the level line of a group that no longer "
        "passes a level, so the group loses the level. Without it, the line stays and check exits 1",
    )
    check.add_argument(
        "--base",
        default="",
        help="judge removal records and clean packages against the merge base with this ref, not HEAD; with "
        "--write-ledger it writes the removal records a change owes since that base",
    )
    add_view_arguments(check)
    check.set_defaults(
        handler=lambda commands, args: commands.check(
            args.index,
            args.write_ledger,
            args.changed,
            args.record_growth,
            view_of(args, "hoglint check"),
            drop_levels=args.drop_levels,
            base=args.base,
            lines=args.lines,
        )
    )
    page = sub.add_parser(
        "help",
        help="print a page: hook, what the pre-commit hook checks and what to do; json, the keys of `--json`; "
        "ci, the `hoglint ci` commands for a CI workflow",
    )
    page.add_argument("topic", choices=("hook", "json", "ci"))
    ledger = sub.add_parser(
        "ledger", help="shrink: remove stale ledger lines; it never adds a line, and keeps level lines"
    )
    ledger.add_argument("action", choices=("shrink",))
    ledger.add_argument(
        "--drop-levels",
        action="store_true",
        help="a person's switch: also remove the level line of a group that no longer passes a level, "
        "so the group loses the level. Without it, shrink keeps such a line and exits 1",
    )
    ledger.set_defaults(handler=lambda commands, args: commands.shrink_ledger(args.drop_levels))
    explain = sub.add_parser(
        "explain",
        help="a rule's page by its name, the labels of a path or module, or why an edge (edge:<id>) was selected",
    )
    explain.add_argument("target")
    explain.set_defaults(handler=lambda commands, args: commands.explain(args.target))
    query = sub.add_parser("query", help="open findings and accepted debt, grouped")
    query.add_argument(
        "--by",
        choices=("owners", "target", "package"),
        required=True,
        help="owners: of the owner module; target: the coupling's target; package: the package label of the line's source module",
    )
    query.add_argument(
        "--json",
        action="store_true",
        help="print one JSON object: rows per group, status and rule; a status is new (blocks), advisory "
        "(a rule that never blocks) or accepted (in the ledger)",
    )
    query.set_defaults(handler=lambda commands, args: commands.query(args.by, args.json))
    compare = sub.add_parser("compare", help="PR mode against the merge base of a ref")
    compare.add_argument("--base", required=True)
    compare.add_argument(
        "--base-engine",
        choices=(BASE_ENGINE_PINNED, BASE_ENGINE_CURRENT),
        default=os.environ.get(BASE_ENGINE_ENV, BASE_ENGINE_PINNED),
        help="pinned (the default): scan the base with the engine the base commit pins. current: scan it with this "
        f"engine, so both sides run one engine; for a replay over old commits. {BASE_ENGINE_ENV} sets the default",
    )
    compare.add_argument(
        "--head",
        default="",
        metavar="REV",
        help="judge this commit's tree, its code and its policy, not the working tree; for a pre-push step, "
        "where unstaged and untracked files must not change the verdict",
    )
    add_view_arguments(compare)
    compare.set_defaults(
        handler=lambda commands, args: commands.compare(
            args.base, view_of(args, "hoglint compare"), args.base_engine == BASE_ENGINE_CURRENT, args.head
        )
    )
    dependents = sub.add_parser(
        "map", help="print the dependents map (tach map's JSON shape) of the repo's Python files; runs no rule"
    )
    dependents.add_argument("--out", type=Path, help="write the map to this file instead of stdout")
    dependents.set_defaults(handler=lambda commands, args: commands.map(args.out))
    watched = sub.add_parser(
        "watched",
        help="per group of a level: the claim, the verdict, the watched files and their closure, and the group graph, as JSON; judges nothing",
        description=(
            "Prints one JSON object (format 2): per group of the level, the file that claims it (or null), "
            "whether the group passes it at this tree, its reasons, and its watched files, each with the first "
            "reason that asks for it. The files are what the level's coverage rules need, every file under its "
            "`watch_zones`, and the package __init__.py files above them. A group's `closure` adds every file of "
            "the group that code outside it imports, what those and the watched files import inside the group, "
            "the package __init__.py files above them, and the paths a symlink runs through. `graph` maps each "
            "group to the groups its files import. `covers` lists, as gitignore-style patterns, the files the run "
            "analyzes at all; a source file under a directory named like a source file (generated.py/) is listed "
            "as not covered, on purpose. `complete` is false when an unknown "
            "can make a set too small; `problems` says why. The same tree, policy and engine give the same bytes. "
            "Exit 0 when it printed an answer, 2 on a config error, 3 when it could not run."
        ),
    )
    watched.add_argument("--level", help="the level; default: the one level with `claimed_by`")
    watched.add_argument("--out", type=Path, help="write the JSON to this file instead of stdout")
    watched.add_argument("--map", type=Path, help="also write the dependents map (as `map` prints it) to this file")
    watched.set_defaults(handler=lambda commands, args: commands.watched(args.level, args.out, args.map))
    explain_config = sub.add_parser("explain-config", help="the expanded config, each key with its source")
    explain_config.set_defaults(handler=lambda commands, args: commands.explain_config())
    scan = sub.add_parser(
        "scan", help=f"write a scan summary (protocol {PROTOCOL}) of code under this policy and engine"
    )
    scan.add_argument("--code-root", type=Path, required=True)
    scan.add_argument("--out", type=Path, required=True)
    scan.add_argument("--tree", default="", help="the git tree id of the code, when it is one")
    scan.add_argument("--scope", type=Path, help="JSON list of modules whose couplings move admission reads")
    scan.set_defaults(
        handler=lambda commands, args: commands.scan(args.code_root.resolve(), args.out, args.tree, args.scope)
    )
    sub.add_parser("engine-id", help="print this engine's id, which names the summaries it stores")
    warm_base = sub.add_parser(
        "warm-base",
        help="store the summary of a base commit that `compare --base` reads; what `hook warm` runs",
        description=(
            "Stores the summary of the base commit that `compare --base <commit>` reads before it scans "
            "the base: the base code under the engine the base pins and the base policy. Scans the base "
            'only when the store lacks it. Writes {"outcome": "stored" or "warmed", "base_engine": '
            "<id>} to --out. Exit 0 when the summary is stored, 3 when it could not run."
        ),
    )
    warm_base.add_argument("--base", required=True, metavar="SHA", help="the base commit")
    warm_base.add_argument("--out", type=Path, required=True, help="the file the outcome goes to")
    warm_base.set_defaults(handler=lambda commands, args: commands.warm_base(args.base, args.out))
    warm_head = sub.add_parser(
        "warm-head",
        help="store the summary of a commit that `compare --head` reads; what `hook warm` runs after warm-base",
        description=(
            "Stores the summary of the commit that `compare --head <commit>` reads before it runs the "
            "head: the commit's tree under the policy it holds and this engine. Runs the head only when "
            'the store lacks it. Writes {"outcome": "stored" or "warmed"} to --out. Exit 0 when the '
            "summary is stored, 3 when it could not run."
        ),
    )
    warm_head.add_argument("--head", required=True, metavar="SHA", help="the commit")
    warm_head.add_argument("--out", type=Path, required=True, help="the file the outcome goes to")
    warm_head.add_argument(
        "--lookup-only", action="store_true", help='on a miss, run nothing and write {"outcome": "missing"}'
    )
    warm_head.set_defaults(handler=lambda commands, args: commands.warm_head(args.head, args.out, args.lookup_only))
    add_hook_parser(sub)
    summary = sub.add_parser("summary", help="the run summary cache for CI: print a commit's key, export or import")
    summary.add_argument("action", choices=("key", "export", "import"))
    summary.add_argument("--ref", default="HEAD", help="the commit whose inputs the key names (key, export)")
    summary.add_argument("--file", type=Path, help="the summary file to write (export) or read (import)")
    summary.set_defaults(handler=lambda commands, args: commands.summary(args.action, args.ref, args.file))
    add_ci_parser(sub)
    return main


def run_in(args: argparse.Namespace, work: Path) -> int:
    """Runs the command; its checkouts go on the way out, also when the run is stopped. A TERM
    while they are removed waits until they are gone (`SigtermDeferred`)."""
    repo = args.repo.resolve()
    commands = Commands(repo, work)
    try:
        check_root(repo)
        with commands.stores.as_current(), ProjectLookup.of_command(repo).as_current():
            return args.handler(commands, args)
    except (ConfigError, RepoRootError) as error:
        problems = error.problems
        sys.stderr.write("config error:\n" + "".join(f"  {problem}\n" for problem in problems))
        if args.command in ("check", "compare"):
            view = View(json=args.json, json_out=args.json_out)
            view.publish(lambda: unjudged_json(args.command, "config", problems, 2, CONFIG_ERROR))
        return 2
    finally:
        with SigtermDeferred():
            commands.snapshots.close()
            BlobReader.close_all()


def command(args: argparse.Namespace) -> int:
    """Runs the command in a work directory, which goes with the run. A TERM while it is removed
    waits until it is gone (`SigtermDeferred`)."""
    batch_mode()
    work = tempfile.TemporaryDirectory(prefix="hoglint-")
    try:
        return run_in(args, Path(work.name))
    finally:
        with SigtermDeferred():
            work.cleanup()


def engine_id() -> str:
    """This engine's id, as `hoglint engine-id` prints it."""
    return LocalEngine().id


def could_not_run(args: argparse.Namespace, reason: str, trace: str = "") -> int:
    """The one line of a command that could not run at all; the hook's command says that the
    commit goes on. HOGLINT_TRACEBACK=1 adds the traceback of a crash."""
    hook = args.command == "check" and getattr(args, "index", False)
    line = (HOOK_COULD_NOT_RUN if hook else COMMAND_COULD_NOT_RUN).format(reason=" ".join(reason.split()).rstrip("."))
    sys.stderr.write(line + "\n")
    # `--json` prints nothing here, so the view takes only `--json-out`. The file gets an object,
    # so a file an earlier run wrote is never read as this run's.
    view = View(json_out=getattr(args, "json_out", None))
    view.publish(lambda: unjudged_json(args.command, "could-not-run", [line], COULD_NOT_RUN, line))
    if trace and os.environ.get(TRACEBACK_ENV) == "1":
        sys.stderr.write(trace)
    return COULD_NOT_RUN


def show_page(topic: str) -> int:
    """Prints a page; it needs no repo, so a reader can run it where the hook failed."""
    sys.stdout.write((PAGES / f"{topic}.md").read_text())
    return 0


def show_engine_id() -> int:
    """Prints this engine's id. It needs no repo: `compare` asks a pinned engine for it before
    that engine's scan, so it finds the summary that engine stored."""
    sys.stdout.write(engine_id() + "\n")
    return 0


def terminate(signum: int, frame: object) -> None:
    """The SIGTERM handler `main` installs. A second TERM while the run unwinds is ignored, so the
    cleanup finishes; a watchdog that cannot wait sends KILL. A first TERM while the checkouts are
    removed waits for the removal (`SigtermDeferred`)."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise Terminated


def main(argv: list[str] | None = None) -> int:
    """Exit 1 means violations, so a run that could not finish exits 3, never 1: an engine error, a
    crash, a Rust panic, which PyO3 raises as a BaseException, and a SIGTERM, such as a hook's
    watchdog sends at its deadline. Python's own SIGTERM handling ends the process on the spot,
    and leaves a base checkout (a full copy of the repo) and its `.git/worktrees` entry behind."""
    commands = parser()
    args = commands.parse_args(argv)
    refuse_flag_conflicts(commands, args)
    if args.command == "help":
        return show_page(args.topic)
    if args.command == "hook":
        return run_hook(args)
    if args.command == "ci":
        return run_ci(args)
    in_main_thread = threading.current_thread() is threading.main_thread()
    previous = signal.signal(signal.SIGTERM, terminate) if in_main_thread else None
    try:
        if args.command == "engine-id":
            return show_engine_id()
        return command(args)
    except Terminated:
        return could_not_run(args, "stopped by SIGTERM")
    except (KeyboardInterrupt, SystemExit):
        raise
    except EngineError as error:
        return could_not_run(args, str(error))
    except BaseException as error:  # noqa: BLE001 - a crash or a panic must exit 3, never 1
        return could_not_run(args, f"{type(error).__name__}: {error}", traceback.format_exc())
    finally:
        if in_main_thread:
            signal.signal(signal.SIGTERM, signal.SIG_DFL if previous is None else previous)


def entry() -> int:
    """The `hoglint` command of the wheel, and `python -m hoglint`."""
    code = main()
    # The collection the interpreter runs at exit walks every live object and frees nothing an exiting process needs back.
    gc.freeze()
    return code
