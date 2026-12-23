"""The hook's check, `check --index --lines` (docs/research/focused-design.md sections 3, 4 and 7).

`FocusedCheck.run` picks one of three modes (`lines.focus` in the JSON names it and why). With the
answer stores off it runs the full check. With no usable index it runs a first run: the full
check, which records a change-store root, and `FocusedBuild` turns that run into the index. With
one it runs the quick check: it links and judges the commit's files against the index, prints the
line report, then patches the index with the commit's files and the stale files it refreshed.
"""

from __future__ import annotations

import gc
import sys
import json
import time
import sqlite3
import tempfile
import dataclasses
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hoglint.config import CONFIG_FILE, Config, ConfigError
from hoglint.core.analysis import AnalysisOptions
from hoglint.core.reader import BuildReader
from hoglint.core.work import (
    measure,
    observations,
    record as record_observation,
    verifying,
    zero_work,
)
from hoglint.focused.evaluate import (
    FocusPlan,
    IndexCounts,
    file_results,
    focused_summary,
    head_lines,
    head_reference,
    merged,
    payers,
    renamed_lines,
    split_obligations,
    with_pack_counts,
)
from hoglint.focused.index import (
    MAX_AGE_SECONDS,
    Changes,
    FileResults,
    FocusedIndex,
    IndexDeleted,
    IndexKey,
    IndexMeta,
    LazyPatch,
    index_policy,
    is_source,
    line_key,
    line_text,
    module_paths,
    named_by,
    repository_of,
    rolled_listing,
    staged_sources,
)
from hoglint.focused.link import REFRESH_CAP, FocusedCapture, IndexMoved, LazyViews, Relist
from hoglint.focused.loader_calls import LOADER_REASON, LoaderCalls
from hoglint.focused.relations import (
    RELATIONS,
    OfferReaders,
    PackageCycles,
    cycle_rules,
    full_run_relations,
    head_results,
    pairs_of,
    records_of,
    written_relations,
)
from hoglint.focused.report import FIRST_RUN, FULL, FocusedLineReport, FocusInfo, IndexHeads, IndexStaleReads
from hoglint.focused.symbols import (
    SYMBOL_CONTEXT,
    SYMBOL_FACTS,
    SYMBOL_INPUTS,
    SYMBOL_READS,
    SYMBOL_WANTED,
    SYMBOL_WRITERS,
    PackSymbols,
    StoredSymbols,
    fact_keys_read,
    reads_symbol_facts,
    symbol_lookups,
    symbol_packs,
)
from hoglint.ledger.cache import change_store
from hoglint.ledger.envelope import Envelope, PolicyFiles
from hoglint.ledger.equality import check_equality
from hoglint.ledger.file import LedgerFile, LineKey
from hoglint.ledger.growth import SRC_MODULE
from hoglint.ledger.listing import TreeListing
from hoglint.ledger.obligations import attribute
from hoglint.ledger.scan import GrowthColumns, ScanSummary, growth_columns
from hoglint.lines import StagedPolicy
from hoglint.model import SCHEMA_VERSION
from hoglint.native import bridge
from hoglint.native.analysis import NativeAnalysis
from hoglint.native.answer_store import (
    EXITS,
    Damage,
    Miss,
    alias_root,
    connect,
    corrupt,
    locked,
    publish,
    root_body,
    root_digest,
)
from hoglint.native.changes import Capture, Observation, delta_overlay, root_key
from hoglint.native.graph import NativeGraph, NativeSink, NativeSymbols
from hoglint.native.plan import kinds_plan
from hoglint.native.queries import NativePackQueries
from hoglint.native.rules import ScopedRuleContext
from hoglint.native.source import NativeGraphSource
from hoglint.plugins import PackReader, SymbolView
from hoglint.project_python import ProjectPython
from hoglint.report import Attributed, Policy, ReadTimeOwners, View
from hoglint.rules.engine import Engine, EngineScope
from hoglint.source import active_packs

if TYPE_CHECKING:
    from hoglint.cli import Commands, Run
    from hoglint.rules.engine import RunResult

# The errors of a first run that found no room: the change store's budget (the `Miss` reasons of
# hoglint/native/answer_store.py) or a full disk under either store (SQLite's text for
# SQLITE_FULL). Each comes back on every try until a prune makes room, so only these back the key
# off (`BUILD_BACKOFF`). Any other failure, such as a store another check holds locked, costs only
# this commit its index: the next check tries a first run again.
CAPACITY_ERRORS = (
    "change store capacity",
    "first root exceeds store capacity",
    "section exceeds store capacity",
    "no space to reclaim",
    "database or disk is full",
)


def policy_files(config: Config, policy_root: Path) -> dict[str, str]:
    """path -> digest of each policy data file `config` names, read under `policy_root`, but the
    ledger and the exceptions file: the quick check reads those from the staged tree itself, and
    an index keyed by them would be rebuilt at every ledger change."""
    ledger = config.ledger
    files = PolicyFiles(config).digests(policy_root)
    return {path: digest for path, digest in files.items() if path not in (ledger.file, ledger.exceptions)}


def index_key(commands: Commands, inputs: Any, config: Config, policy_root: Path) -> IndexKey:
    """The key of section 2.1: repository, engine, framework, analysis settings and policy, with
    the bytes of the policy's data files read under `policy_root`."""
    judged = inputs.judged
    source = commands.source
    assert isinstance(source, NativeGraphSource)
    analysis = source.memo_config(judged, active_packs(judged), inputs.packs)
    python = sys.version + "\0" + ProjectPython.current().builtins_digest()
    return IndexKey(
        commands.snapshots.calls.get(("common-dir", commands.repo), lambda: repository_of(commands.repo)),
        commands.engine.id,
        commands.engine.framework(config),
        analysis,
        python,
        index_policy(config.expanded, policy_files(config, policy_root)),
    )


def no_root(candidate: ScanSummary | None, work: dict[str, Any]) -> str:
    """Why a first run published no root, as the index error says it: a run that is incomplete
    records nothing, so its cause is named, else what the publication reported."""
    if candidate is not None and candidate.extractor_failed:
        reason = "incomplete (extractor failed)"
    elif candidate is not None and candidate.unread:
        reason = "incomplete (unread sources)"
    else:
        reason = work.get("full", "")
    return f"no root was published: {reason}" if reason else "no root was published"


def patch_outcome(error: BaseException) -> str:
    """`lines.focus.patch` after a patch that raised `error`. A store that turns the write down
    (`Miss`) or a write lock another check holds is a patch that gave up, as one that lost the
    race to another check; anything else is an error, store damage included."""
    if isinstance(error, Miss) and not isinstance(error, Damage):
        return f"gave up: {error}"
    if isinstance(error, sqlite3.OperationalError) and locked(error):
        return f"gave up: {error}"
    return f"error: {type(error).__name__}"


@dataclass(frozen=True)
class IndexParts:
    """What the index takes from a first run: the staged tree's source blobs, each file's
    results, and the lookups (the pack symbol facts and, when the policy has them, the
    relations)."""

    blobs: dict[str, str]
    results: dict[str, FileResults]
    lookups: dict[str, Any]


class FocusedBuild:
    """A quick check's first run: the capture its full check records the link into, and the index
    built from that run (`record`, which `Commands.check_tree` calls before the report). The index
    is a cache: a failure leaves no index, says why in `error`, and never fails the check. With
    `symbols`, the config of a check whose served rules read pack symbol facts, the run also
    reads what the packs' symbol hooks give, while the build still holds its records."""

    def __init__(
        self,
        key: IndexKey,
        reason: str,
        index: FocusedIndex,
        listing: Any,
        capture: Capture,
        focus: dict[str, Any] | None = None,
        symbols: Config | None = None,
    ) -> None:
        self.key = key
        self.reason = reason
        self.index = index
        self.listing = listing
        self.capture = capture
        # The run's `lines.focus`: the report prints it after `record`, so the build's error is in it.
        self.focus = focus if focus is not None else {}
        self.built = False
        self.error = ""
        self.symbols = symbols
        # What the symbol hooks gave (`symbol_lookups`), once the run read them.
        self.symbol_lookups: dict[str, Any] | None = None
        capture.after_run = self.record
        if symbols is not None:
            capture.after_packs = self.read_symbols

    def read_symbols(self, reader: PackReader, link: Any) -> None:
        """The symbol hooks' lookups of the run's build (`Capture.after_packs`). A hook that
        raises leaves no index, as any other failure to read what the index takes."""
        assert self.symbols is not None
        self.symbol_lookups = None
        try:
            self.symbol_lookups = symbol_lookups(self.symbols, SymbolView(reader, link))
        except EXITS:
            raise
        except BaseException as error:  # noqa: BLE001 - the index is a cache: a panic too never fails the check
            self.error = f"{type(error).__name__}: {error}"

    def record(self, run: Run, candidate: ScanSummary | None) -> None:
        """Publishes the run's root into the change store, then builds the index from it. What the
        index takes from the run is read first, while the link can still read its stored
        candidates: Python publishes only with them closed."""
        active = self.capture
        work = active.work if active.work is not None else {}
        parts = self.index_parts(run, candidate)
        active.close_candidates()
        inputs = active.inputs
        if isinstance(run.graph, NativeGraph) and inputs is not None and candidate is not None:
            try:
                if candidate.unread or candidate.extractor_failed or not candidate.envelope.inputs:
                    work["full"] = "incomplete"
                else:
                    observation = Observation(
                        inputs, candidate.envelope, bridge.load(), change_store(), active.listing_delta, active.repair
                    )
                    observation.observe(run.graph.link, work, verifying.get())
            except EXITS:
                raise
            except BaseException as error:  # noqa: BLE001 - PyO3 panic exceptions bypass Exception
                work["full"] = str(error)
        try:
            self.build(parts, candidate, work)
        except EXITS:
            raise
        except Exception as error:  # noqa: BLE001 - the index is a cache: it never fails the check
            self.error = f"{type(error).__name__}: {error}"
        if (
            active.images is not None
            and candidate is not None
            and not candidate.unread
            and not candidate.extractor_failed
        ):
            active.images.commit()
            work["rule_shard_bytes_read"] = active.images.read_bytes
            work["rule_shard_bytes_written"] = active.images.written
        record_observation(self.capture.tree, work)
        self.focus["error"] = self.error

    def index_parts(self, run: Run, candidate: ScanSummary | None) -> IndexParts | None:
        """What the index takes from the run, or None when there is none to take; a failure to
        read it says why in `error`."""
        symbols = run.graph.symbols
        if candidate is None or not isinstance(run.graph, NativeGraph) or not isinstance(symbols, NativeSymbols):
            return None
        try:
            blobs = staged_sources(self.listing)
            core_count = run.graph.link.core_count()
            results = file_results(run.result, run.graph.modules, blobs, candidate.incomplete, core_count)
            facts = {name: dict(values) for name, values in symbols.added.items()}
            writers = {pack: sorted(keys) for pack, keys in sorted(symbols.writers.items())}
            lookups: dict[str, Any] = {SYMBOL_FACTS: facts, SYMBOL_WRITERS: writers}
            relations = full_run_relations(run, results, blobs)
        except EXITS:
            raise
        except BaseException as error:  # noqa: BLE001 - the index is a cache: a panic too never fails the check
            self.error = f"{type(error).__name__}: {error}"
            return None
        if self.symbols is not None:
            if self.symbol_lookups is None:
                self.error = self.error or "the run read no symbol inputs"
                return None
            lookups.update(self.symbol_lookups)
        if relations is not None:
            lookups[RELATIONS] = relations
        return IndexParts(blobs, results, lookups)

    def build(self, parts: IndexParts | None, candidate: ScanSummary | None, work: dict[str, Any]) -> None:
        inputs = self.capture.inputs
        if (
            parts is None
            or inputs is None
            or candidate is None
            or "publish_error" in work
            or "objects_written" not in work
        ):
            self.error = self.error or work.get("publish_error") or no_root(candidate, work)
            return
        source = root_key(inputs, candidate.envelope, inputs.tree)
        with connect(change_store()) as db:
            root = alias_root(db, source, self.key.repository, self.key.identity)
        self.index.build(self.key, root, parts.blobs, inputs.identity(), parts.results, parts.lookups, self.reason)
        self.built = True

    def out_of_capacity(self) -> bool:
        """Whether the build failed because a store had no room (`CAPACITY_ERRORS`). Every path
        of a failure ends in `error` as text: the publication's error, the reason no root was
        published, or the exception the build raised."""
        return not self.built and any(text in self.error for text in CAPACITY_ERRORS)


@dataclass(frozen=True)
class PatchRelations:
    """What a patch reads to write the index's relations (hoglint/focused/relations.py): whether
    the index holds them, the cycle rules' edge counts of the check, the judged files whose
    results stay as the index holds them, and the index's blob map the check started from."""

    held: bool
    cycles: PackageCycles | None
    unwritten: frozenset[str]
    index_blobs: Mapping[str, str]


@dataclass(frozen=True)
class FocusedSetup:
    """What both passes of one focused check read, read once: the index's meta and blob map, the
    staged listing and its source blobs, the commit against the index with no stale add linked
    (`changes`), the commit files' stored results and HEAD blobs, the index's relations, the focus
    plan, the pack symbol facts with what reads them (`symbols`), the modules (module -> path) of
    the commit's and of the stale files, and the ledger lines the index counts short (`short`)."""

    meta: IndexMeta
    index_blobs: dict[str, str]
    listing: TreeListing
    staged_blobs: dict[str, str]
    changes: Changes
    results: dict[str, list[FileResults]]
    heads: dict[str, str]
    relations: dict[str, Any] | None
    plan: FocusPlan
    symbols: PackSymbols
    at_heads: dict[str, FileResults]
    guessed: set[str]
    commit_modules: dict[str, str]
    stale_modules: dict[str, str]
    short: set[LineKey]

    def index_at_head(self) -> bool:
        """Whether the index holds every commit file as HEAD has it, a file either side lacks
        included. Else the index judged some file outside the commit beside another version of a
        commit file, such as after a first run that built it from this commit's staged tree, and
        its counts of that file may not be HEAD's."""
        return all(self.index_blobs.get(path) == self.heads.get(path) for path in self.changes.commit)


@dataclass(frozen=True)
class PayerRefresh:
    """A pass whose block has payers only in stale files (`files`): the next pass links them at
    their staged blobs. `linked` holds the stale adds the rolled listing needs for that."""

    files: frozenset[str]
    linked: frozenset[str]


@dataclass(frozen=True)
class HandOff:
    """A quick check that leaves the verdict to the full check, or to a first run (`rebuild`),
    with why and the error that caused it. With `repair`, that first run writes the change store
    anew: a section it holds already would keep its damaged bytes, and the next check would meet
    them again. A pass returns it, and the full check runs once the
    pass's frames are gone: they hold the quick link, its views and its judgment, and a full
    check or a first run beside them would hold two links at once."""

    reason: str
    error: str = ""
    rebuild: bool = False
    repair: bool = False


# The hand-off of a commit whose index cannot tell whether the commit made a ledger line stale in a
# file it does not stage (`FocusedCheck.stale_outside`).
STALE_OUTSIDE = "a stale ledger line outside the commit, and an index that read other versions of the commit's files"


def unknown_stale(report: FocusedLineReport, info: FocusInfo) -> str:
    """Why the verdict needs the full check, or "": a stale ledger line whose HEAD count the index
    does not know. Only HEAD's count tells whether the commit dropped the line's findings, which
    blocks, or the line was stale before it, which does not."""
    totals = info.head_totals
    if any(key in totals and totals[key] is None for key in report.stale_split.other):
        return "a stale ledger line whose count at HEAD the index does not know"
    return ""


def unknown_origin(report: FocusedLineReport) -> str:
    """Why the verdict needs the full check, or "": an unknown the commit owns in a file whose HEAD
    blob the index never judged. Only HEAD's own unknowns tell whether the commit added it, which
    blocks, or edited the line of an old one, which does not."""
    if report.owns_unattributed():
        return "an unknown on a staged line of a file whose HEAD blob the index never judged"
    return ""


def pack_made_stale(report: FocusedLineReport, plan: FocusPlan, pack_lines: set[LineKey]) -> str:
    """Why the verdict needs the full check, or "": a ledger line that a pack's edge may count, stale
    or dropped by the staged ledger. That is a line of a rule that reads edges only a pack makes or
    attributes only a pack sets, or one that such an edge of a core kind counted in a first run
    (`pack_lines`). The quick link holds neither, so the line's findings may still be there: a stale
    line may be none, and a dropped one may uncover them."""
    stale = report.stale_split.caused | report.stale_split.other
    if any(line[0] in plan.pack_read or line in pack_lines for line in stale):
        return "a stale ledger line that a pack's edge may count"
    if any(line[0] in plan.pack_read or line in pack_lines for line in report.changes.dropped):
        return "a dropped ledger line that a pack's edge may count"
    return ""


def gap_blocks(report: FocusedLineReport, plan: FocusPlan) -> str:
    """Why the verdict needs the full check, or "": a finding or an unknown that blocks, of a rule
    that reads an attribute a pack sets on core edges. The quick link reads the attribute as absent,
    so `!=` or `not` can match here and not in the full check."""
    unknowns, _ = report.unknowns_split
    rules = {finding.rule for finding in report.findings.blocking} | {item.rule for item, _ in unknowns}
    if not rules.isdisjoint(plan.gaps):
        return "a row that blocks, of a rule that reads an attribute a pack sets"
    return ""


class FocusedCheck:
    """The hook's check (the module's docstring)."""

    def __init__(
        self,
        commands: Commands,
        policy_root: Path,
        config: Config,
        tree: str,
        head: str,
        view: View,
        policy_paths: list[str] | None,
    ) -> None:
        self.commands = commands
        self.repo = commands.repo
        self.policy_root = policy_root
        self.config = config
        self.tree = tree
        self.head = head
        self.view = view
        self.policy_paths = policy_paths
        self.index = FocusedIndex()
        # The exit code of the report this check printed, once it printed one.
        self.published: int | None = None
        # The staged policy diff and HEAD's ledger, once read (`staged_policy`, `head_ledger`).
        self.staged_changes: StagedPolicy | None = None
        self.head_ledgers: tuple[LedgerFile | None] | None = None

    # ── entry ──

    def run(self) -> int:
        """The mode of this check, first match wins:
        1. the answer stores off (`HOGLINT_NO_ANSWER_CACHE=1`): the full check, which records nothing;
        2. a first run of the key that found no room in a store within `BUILD_BACKOFF`: the full
           check (`index.py`);
        3. no usable index (`missing`): a first run;
        4. else the quick check, which hands some commits to the full check itself.
        A failed build leaves no index, so the backoff comes before the first run: else every
        check after a build that found no room would pay a first run again. Any other failed
        build backs nothing off, as a store another check holds locked is free again soon. The
        key holds the staged policy, so a commit that stages a new policy gets a first run, whose
        index the commits after it read once the policy is committed. With the stores off the
        check is main's full check, JSON included, so it prints no `lines.focus`."""
        commands = self.commands
        if not commands.stores.on("changes"):
            return self.check_tree(self.view)
        files_root = commands.runner.files_root(self.repo, self.tree, self.config)
        ledger = LedgerFile.read(self.policy_root / self.config.ledger.file)
        exceptions = commands.policies.exceptions(self.policy_root)
        inputs = commands.runner.inputs(
            self.policy_root,
            self.repo,
            True,
            self.tree,
            ledger,
            files_root,
            False,
            exceptions,
            self.config,
            scoped=True,
        )
        key = index_key(commands, inputs, self.config, self.policy_root)
        try:
            failed = self.index.recent_failure(key)
            meta = None if failed else self.index.meta(key)
            reason = "" if failed else self.missing(key, meta)
        except IndexDeleted as error:
            return self.first_run(key, f"index unusable: {error}")
        except (sqlite3.Error, OSError, Miss) as error:
            if isinstance(error, sqlite3.DatabaseError) and corrupt(error):
                # The change store: the index deletes its own malformed store (`FocusedIndex.whole`).
                return self.first_run(key, f"index unusable: {error}", repair=True)
            # A store that cannot be read costs a full check, never the check (principle 3).
            return self.full_check("the index cannot be read", f"{type(error).__name__}: {error}")
        if failed:
            return self.full_check(f"an earlier failure of this index: {failed}")
        if meta is None or reason:
            return self.first_run(key, reason)
        outcome = self.quick(key, inputs, files_root)
        if not isinstance(outcome, HandOff):
            return outcome
        # Once the pass judged, the quick link sits in the rule context's reference cycles (the
        # labeler and the context name each other, and so do each rule and the context), and a
        # native run turns the cyclic collector off (`batch_mode`): only a collection frees it
        # before the next link starts.
        gc.collect()
        if outcome.rebuild:
            return self.first_run(key, outcome.reason, outcome.repair)
        return self.full_check(outcome.reason, outcome.error)

    def quick(self, key: IndexKey, inputs: Any, files_root: Any) -> int | HandOff:
        """The quick check's exit code, or the hand-off it asks for. An exception's traceback holds
        the frames of the pass that raised it until its `except` block ends, so a hand-off runs
        only after this returns (`HandOff`)."""
        try:
            # The index reads of the check share one sidecar connection; it closes before the
            # hand-off runs.
            with self.index.reading():
                # Read again: `run` read the meta before the snapshot that all the reads here share.
                meta = self.index.meta(key)
                if meta is None:
                    return HandOff("no index", rebuild=True)
                return self.focused(key, meta, inputs, files_root)
        except IndexMoved:
            return HandOff("another check moved the index")
        except (Miss, Damage) as error:
            return HandOff(f"index unusable: {error}", rebuild=True, repair=isinstance(error, Damage))
        except ConfigError:
            # Only a run of HEAD's tree tells whether the staged code caused it (`Commands.check`).
            return HandOff("a config error that the code gives")
        except EXITS:
            raise
        except BaseException as error:  # noqa: BLE001 - a native panic too: the full check still decides
            return self.failed(error)

    def failed(self, error: BaseException) -> int | HandOff:
        """A quick check that raised: the full check gives this commit's verdict, and the next
        check of the key tries the quick check again. Not a first run: a bug that fails each quick
        check would then make each commit pay one. Not the backoff either: a crash comes from what
        one commit holds, and a backoff would send every check of the key to the full check for
        `BUILD_BACKOFF`, while the crash costs only the quick check's time on top of this one full
        check. But a change store that SQLite calls malformed fails each check until a first run
        replaces it. A check that printed its report already keeps that verdict: a second report
        would contradict it."""
        problem = f"{type(error).__name__}: {error}"[:2000]
        if self.published is not None:
            return self.published
        if isinstance(error, sqlite3.DatabaseError) and corrupt(error):
            return HandOff(f"index unusable: {error}", rebuild=True, repair=True)
        return HandOff("the quick check failed", problem)

    def missing(self, key: IndexKey, meta: IndexMeta | None) -> str:
        """Why the index with `meta` cannot serve this check, or "" when it can (section 3.1). The
        key holds the policy (`index_policy`), so an index never serves a policy it was not built
        under: a policy without one finds no index."""
        if meta is None:
            return "no index"
        with connect(change_store()) as db:
            body = root_body(db, key.identity)
        if body is None:
            return "no root"
        if root_digest(body) != meta.root and self.index.torn(key, meta.root):
            return "torn patch"
        if time.time() - meta.created > MAX_AGE_SECONDS:
            return "the index is older than 7 days"
        return ""

    # ── the first run ──

    def first_run(self, key: IndexKey, reason: str, repair: bool = False) -> int:
        """The full check, recorded, then made the index (section 3). A policy with outputs
        writes them from the full graph on every check, so it gets no index. `repair`: a damaged
        change store is written anew (`HandOff`)."""
        if self.config.outputs:
            return self.full_check("configured outputs")
        lock = self.index.build_lock(key)
        try:
            taken = lock.take()
        except OSError as error:
            return self.full_check("the index cannot be locked", str(error))
        if not taken:
            # Another worktree of this clone runs a first run now, under this key or another. The
            # next check after it ends finds this key's index, or builds it.
            return self.full_check("another check is building the index")
        try:
            return self.locked_first_run(key, reason, repair)
        finally:
            lock.release()

    def locked_first_run(self, key: IndexKey, reason: str, repair: bool) -> int:
        commands = self.commands
        listing = commands.policies.listings.tree(self.repo, self.tree)
        focus = {"mode": FIRST_RUN, "reason": reason, "index": key.short, "error": ""}
        plan = FocusPlan(self.config)
        served = [spec for spec in self.config.rules.values() if plan.served(spec)]
        symbols = self.config if reads_symbol_facts(self.config, served) else None
        with measure(collect=observations.get() is not None) as work:
            capture = Capture(self.tree, work=work, repair=repair)
            build = FocusedBuild(key, reason, self.index, listing, capture, focus, symbols)
            # A stored summary would stand in for the run, and only a run records a root to build
            # the index from.
            memo, commands.memo = commands.memo, None
            view = dataclasses.replace(self.view, focus=focus)
            try:
                # A late read of a stored candidate that fails runs the check again without
                # them (`Capture.evaluate`); nothing is printed before the run is judged.
                code = capture.evaluate(lambda: self.check_tree(view, capture))
            finally:
                commands.memo = memo
        if build.out_of_capacity():
            self.remember_failure(key, build.error)
        return code

    def remember_failure(self, key: IndexKey, reason: str) -> None:
        """Records a first run that found no room, for the backoff. A store that cannot take the
        record only means the next check tries again: the verdict is given already."""
        try:
            self.index.record_failure(key, reason)
        except (sqlite3.Error, OSError, Miss):
            return

    # ── a focused check ──

    def focused(self, key: IndexKey, meta: IndexMeta, inputs: Any, files_root: Any) -> int | HandOff:
        """One focused check: one setup, then at most two passes. A block whose payers sit in
        stale files runs the second pass with those files refreshed (`PayerRefresh`), which costs
        a second link and judgment in this process instead of the full check."""
        commands = self.commands
        staged = self.view.staged
        assert staged is not None
        if self.stages_policy():
            return HandOff("a staged policy file")
        index_blobs = self.index.blobs(key)
        listing = commands.policies.listings.tree(self.repo, self.tree)
        staged_blobs = staged_sources(listing)
        changes = Changes.of(index_blobs, staged_blobs, staged.paths)
        if not changes.commit:
            return self.unchanged(key, inputs, files_root, changes)
        setup = self.setup(key, meta, inputs, index_blobs, listing, staged_blobs, changes)
        uncovered = setup.symbols.uncovered() if changes.dirty or changes.stale else ""
        if uncovered:
            return HandOff(uncovered, rebuild=True)
        first = self.focused_pass(key, inputs, files_root, setup, frozenset(), frozenset())
        if not isinstance(first, PayerRefresh):
            return first
        # The first pass's link sits in reference cycles, as before a hand-off (`run`).
        gc.collect()
        second = self.focused_pass(key, inputs, files_root, setup, first.files, first.linked)
        assert not isinstance(second, PayerRefresh), "a pass that refreshed payers never asks for another"
        return second

    def setup(
        self,
        key: IndexKey,
        meta: IndexMeta,
        inputs: Any,
        index_blobs: dict[str, str],
        listing: TreeListing,
        staged_blobs: dict[str, str],
        changes: Changes,
    ) -> FocusedSetup:
        """What both passes read of the index and the staged tree, read once."""
        results = self.index.results(key, changes.commit)
        staged = self.view.staged
        assert staged is not None
        heads = {path: staged.head_blobs[path] for path in changes.commit if path in staged.head_blobs}
        relations = self.index.lookup(key, RELATIONS)
        facts = self.index.lookup(key, SYMBOL_FACTS) or {}
        native = bridge.load()
        roots = list(self.commands.source.core_config(inputs.judged).source_roots)
        at_heads, guessed = head_results(results, heads, index_blobs)
        plan = FocusPlan(inputs.judged)
        served = [spec for spec in inputs.judged.rules.values() if plan.served(spec)]
        symbols = PackSymbols(
            facts, fact_keys_read(inputs.judged, served), symbol_packs(inputs.judged), self.stored_symbols(key)
        )
        commit_modules = module_paths(native, roots, changes.commit)
        judged_at_head = {path: at_heads[path] for path in heads if path not in guessed}
        return FocusedSetup(
            meta=meta,
            index_blobs=index_blobs,
            listing=listing,
            staged_blobs=staged_blobs,
            changes=changes,
            results=results,
            heads=heads,
            relations=relations,
            plan=plan,
            symbols=symbols,
            at_heads=at_heads,
            guessed=guessed,
            commit_modules=commit_modules,
            stale_modules=module_paths(native, roots, changes.stale),
            short=self.short_lines(inputs.ledger.lines, plan, commit_modules, judged_at_head),
        )

    def stored_symbols(self, key: IndexKey) -> StoredSymbols | None:
        """What the index's first run stored of the packs' symbol hooks, or None when it stored
        none. Each file's reads, the largest part, load only when a patch needs them."""
        context = self.index.lookup(key, SYMBOL_CONTEXT)
        wanted = self.index.lookup(key, SYMBOL_WANTED)
        inputs = self.index.lookup(key, SYMBOL_INPUTS)
        writers = self.index.lookup(key, SYMBOL_WRITERS)
        if context is None or wanted is None or inputs is None or writers is None:
            return None
        return StoredSymbols(context, wanted, inputs, writers, lambda: self.index.lookup(key, SYMBOL_READS) or {})

    def capture(
        self, key: IndexKey, inputs: Any, setup: FocusedSetup, payer_files: frozenset[str], linked: frozenset[str]
    ) -> FocusedCapture:
        """The active target of one link: a pass's, or its link again after a `Relist`."""
        staged = self.view.staged
        assert staged is not None
        changes = setup.changes
        if linked:
            changes = Changes.of(setup.index_blobs, setup.staged_blobs, staged.paths, linked)
        offers = None
        if setup.relations is not None:
            offers = OfferReaders.of(
                self.index,
                key,
                inputs.judged,
                setup.at_heads,
                setup.guessed,
                setup.commit_modules,
                changes.commit,
                changes.stale,
            )
        return FocusedCapture(
            self.tree,
            work=zero_work(),
            identity=key.identity,
            root=setup.meta.root,
            changes=changes,
            staged=setup.staged_blobs,
            stale_modules=dict(setup.stale_modules),
            payer_files=payer_files,
            linked=linked,
            refreshed=set(linked),
            lazy=self.lazy_views(key, setup, inputs.judged),
            offers=offers,
            symbols=setup.symbols,
        )

    def focused_pass(
        self,
        key: IndexKey,
        inputs: Any,
        files_root: Any,
        setup: FocusedSetup,
        payer_files: frozenset[str],
        linked: frozenset[str],
    ) -> int | PayerRefresh | HandOff:
        """One link and judgment of the commit. A commit that imports stale files the index lacks
        links again before its first link round, with those files in the rolled listing
        (`Relist`). Returns the exit code, the payer refresh the next pass runs, or a hand-off."""
        meta = setup.meta
        index_blobs = setup.index_blobs
        results = setup.results
        heads = setup.heads
        relations = setup.relations
        capture = self.capture(key, inputs, setup, payer_files, linked)
        try:
            try:
                graph = self.build(capture, inputs, setup)
            except Relist as relist:
                capture.close_candidates()
                capture = self.capture(key, inputs, setup, payer_files, relist.paths)
                graph = self.build(capture, inputs, setup)
            changes = capture.changes
            assert changes is not None
            offers = capture.offers
            if capture.capped:
                # The stale files this commit reads reached the refresh cap: the index is too old
                # for it, and a first run rebuilds it for the commits after this one too.
                return HandOff("the refresh cap", rebuild=True)
            if capture.loader_files:
                # The first run stores what these calls load. One that already read every such file
                # at its staged blob, as the first run a retry follows, holds it.
                unread = not (changes.dirty | capture.refreshed).isdisjoint(capture.loader_files)
                return HandOff(LOADER_REASON, rebuild=unread or bool(capture.symbols_moved))
            if capture.symbols_moved:
                return HandOff(capture.symbols_moved, rebuild=True)
            readers = self.offer_readers(capture, graph)
            if offers is not None and offers.hand_off:
                return HandOff(offers.hand_off)
            judged = self.judged(capture, graph)
            plan = setup.plan
            deferred = set(plan.deferred())
            reader_results = self.index.results(key, readers) if readers else {}
            base = {line for versions in results.values() for version in versions[:1] for line in version.counts}
            base |= {
                line for versions in reader_results.values() for version in versions[:1] for line in version.counts
            }
            base |= {line_text(line) for line in self.staged_policy(inputs).dropped}
            # A commit file whose HEAD blob the index never judged holds only another blob's
            # counts, which lack a line the staged code dropped: judge the ledger lines that may
            # sit in it, so a stale one is seen (`unknown_stale`).
            base |= {
                line_text(line)
                for line in self.head_stale_lines(inputs.ledger.lines, setup.guessed, setup.commit_modules)
            }
            base |= {line_text(line) for line in setup.short}
            judged_paths = frozenset(graph.modules[module] for module in judged if module in graph.modules)
            cycles = self.package_cycles(key, setup, inputs.judged, changes, judged_paths, inputs.ledger)
            counts = IndexCounts(
                self.index,
                key,
                frozenset(changes.commit | capture.refreshed | readers),
                frozenset(changes.stale),
                base,
                frozenset(deferred),
                pack_read=plan.pack_read,
                cycles=cycles,
            )
            # An offer reader is not in the commit and not stale: HEAD, the staged tree and the
            # index hold one blob of it.
            counts.heads = head_lines(reader_results, {path: index_blobs[path] for path in readers}, index_blobs)
            scope = EngineScope(
                sources=frozenset(judged),
                places=frozenset(changes.commit),
                deferred=plan.deferred(),
                lines=counts,
                trace=capture.lazy is not None,
            )
            # Not the runner's index cache (`Runner.index_of`): it holds the graph for the life of
            # the process, so a hand-off after the judgment, or a payer refresh's second pass,
            # would link again with this link still alive.
            engine = Engine(inputs.judged, graph, inputs.rules, None, scope)
            result = engine.evaluate(inputs.ledger, inputs.exceptions)
            ctx = engine.ctx
            assert isinstance(ctx, ScopedRuleContext)
            if cycles is not None and cycles.hand_off:
                return HandOff(cycles.hand_off)
            summary = focused_summary(
                result,
                inputs.judged,
                graph.modules,
                ctx.modules,
                Envelope(),
                (self.policy_root, self.repo),
                inputs.exceptions,
                inputs.ledger,
            )
            reference = head_reference(results, heads, index_blobs)
            head_stale = setup.guessed
            known, unknown = split_obligations(summary.incomplete, graph.modules, head_stale)
            labels = attribute(known, reference)
            labels.update(attribute(unknown, None))
            attributed = Attributed(labels, "the focused index at HEAD's blobs", "HEAD")
            info = self.info(
                key,
                capture,
                changes,
                results,
                plan,
                deferred,
                ctx,
                counts,
                heads,
                index_blobs,
                head_stale,
                setup.commit_modules,
                setup.short,
            )
            head_ledger = self.head_ledger(inputs.ledger)
            report = self.line_report(summary, files_root, attributed, inputs, info, head_ledger)
            pack_lines = {
                line_key(text)
                for stored in (results, reader_results)
                for versions in stored.values()
                for version in versions
                for text in version.pack_lines
            }
            undecided = (
                unknown_stale(report, info)
                or pack_made_stale(report, plan, pack_lines)
                or gap_blocks(report, plan)
                or unknown_origin(report)
            )
            if undecided:
                return HandOff(undecided)
            reason, doubted = self.moves_decide(report, head_ledger, counts, key, capture.stale_modules)
            # The change core publishes with its candidate reads closed (`FocusedBuild.record`); so does this.
            capture.close_candidates()
            # Refresh links a stale file that the index and the staged tree both hold. A stale add,
            # which only the staged tree holds, goes into the rolled listing of the second pass
            # instead (`linked`), as a relist puts it there.
            refreshable = changes.modified_stale | changes.added_stale
            if doubted and not payer_files and doubted <= refreshable and len(doubted) <= REFRESH_CAP:
                return PayerRefresh(doubted, capture.linked | (doubted & changes.added_stale))
            if reason:
                return HandOff(reason)
            if self.stale_outside(key, setup, inputs.ledger, report, counts):
                # With a stale file the index was built from another tree than this one, and a first
                # run makes its counts true for the commits after this one too. With none, a first
                # run would build the same index again.
                return HandOff(STALE_OUTSIDE, rebuild=bool(changes.stale))
            # An offer reader's results are of the staged offers, and the index's rows of it
            # stand for HEAD's: they move only with a commit that passes.
            unwritten = frozenset() if report.exit_code() == 0 else frozenset(readers)
            # Before the report is printed, so that its JSON says what became of the index.
            info.patch = self.patch(
                key,
                meta.root,
                capture,
                graph,
                result,
                summary,
                changes,
                results,
                judged,
                plan,
                ctx,
                PatchRelations(relations is not None, cycles, unwritten, index_blobs),
            )
            return self.publish(report)
        finally:
            capture.close_candidates()

    def stages_policy(self) -> bool:
        """Whether the commit stages a policy file other than the ledger: the config, a file it
        extends, a data file it names or the exceptions file. The first three can change a rule's
        identity, growth key or ledger columns, and the index's counts and HEAD's ledger are keyed
        by the old ones. A problem in a staged exceptions file blocks, and only a run of the whole
        tree tells whether an exception matches a finding. Without the list of policy paths, every
        commit counts as one."""
        staged = self.view.staged
        assert staged is not None
        if self.policy_paths is None:
            return True
        return not staged.paths.isdisjoint(set(self.policy_paths) - {self.config.ledger.file})

    def unchanged(self, key: IndexKey, inputs: Any, files_root: Any, changes: Changes) -> int | HandOff:
        """A commit that stages no source file: nothing to link or judge. Only the ledger lines a
        staged ledger drops are counted, from the index (row 23); nothing is patched."""
        dropped = self.staged_policy(inputs).dropped
        deferred = frozenset(FocusPlan(inputs.judged).deferred())
        lines = {line_text(line) for line in dropped}
        counts = IndexCounts(self.index, key, frozenset(), frozenset(changes.stale), lines, deferred)
        scan = counts.scan({}, inputs.judged)
        summary = ScanSummary(schema=SCHEMA_VERSION, lines=scan)
        summary.equality = check_equality(scan, counts.restricted(inputs.ledger), SCHEMA_VERSION)
        summary.advisory = frozenset(spec.id for spec in inputs.judged.rules.values() if spec.report == "advisory")
        info = FocusInfo(index=key.short, stale_files=len(changes.stale), head_totals=dict.fromkeys(counts.lines))
        attributed = Attributed({}, "the focused index", "HEAD")
        head_ledger = self.head_ledger(inputs.ledger)
        report = self.line_report(summary, files_root, attributed, inputs, info, head_ledger)
        reason, _ = self.moves_decide(report, head_ledger, counts, key, {})
        if not reason:
            return self.publish(report)
        return HandOff(reason)

    def lazy_views(self, key: IndexKey, setup: FocusedSetup, config: Config) -> LazyViews | None:
        """What the check needs to install only the views its judgment reads (docs/research/focused-design.md
        "Cut A2"), or None to install every view and keep no lazy part. That is so with two symbol
        assignments: they can set a field apart on any symbol, so the conflict check reads every
        symbol's view."""
        if sum(1 for assign in config.assigns if assign.symbols is not None) > 1:
            return None
        kinds = json.dumps(kinds_plan(config), separators=(",", ":"), sort_keys=True)
        digest = sha256(kinds.encode()).hexdigest()
        return LazyViews(
            store=self.index.hand_outs(key),
            data=self.index.lazy(key, setup.meta.root, digest),
            kinds=kinds,
            digest=digest,
            symbol_facts=[(name, list(values.items())) for name, values in setup.symbols.facts.items()],
        )

    def lazy_patch(self, capture: FocusedCapture, graph: NativeGraph, ctx: ScopedRuleContext) -> LazyPatch | None:
        """What the patch writes of the lazy parts: the evaluator's symbol page, and the hand-outs
        of every module after a check that installed every view, else of the modules it linked.
        None drops them."""
        lazy = capture.lazy
        if lazy is None:
            return None
        page = ctx.evaluator.symbol_page()
        if page is None:
            return None
        full = lazy.mode != "lazy"
        records = graph.link.hand_out_records(None if full else lazy.modules)
        return LazyPatch(lazy.digest, page[0], page[1], page[2], records, full)

    def build(self, capture: FocusedCapture, inputs: Any, setup: FocusedSetup) -> NativeGraph:
        """The focused link (section 4, steps 4 to 7): `NativeAnalysis` on the rolled listing with
        the capture as the active target, then the index's pack symbol facts, then a frozen link."""
        assert capture.changes is not None
        source = self.commands.source
        judged = inputs.judged
        packs = active_packs(judged)
        options = AnalysisOptions(
            repo=self.repo,
            config=source.core_config(judged),
            work_dir=Path(tempfile.mkdtemp(dir=source.work_dir)),
            staged=True,
            needs=source.fact_needs(packs),
            tree=self.tree,
            listing=rolled_listing(setup.listing, capture.changes.rolled, setup.staged_blobs),
            stores=source.stores,
            facts=source.facts,
            capture=capture,
        )
        analysis = NativeAnalysis(options).run()
        if capture.inputs is not None and capture.inputs.identity() != setup.meta.inputs:
            raise Miss("link inputs differ from the index's")
        graph = analysis.graph
        symbols = setup.symbols
        # A view install drops the facts, so the lazy install's own add may be gone by now.
        if symbols.facts:
            NativeSink(graph).add_symbols(symbols.facts)
        records = analysis.build.store.records
        loaders = LoaderCalls(records, options.needs)
        capture.loader_files = loaders.files(capture.changes.commit | capture.refreshed)
        # A commit file at the index's own blob had its facts written by the first run. The
        # symbol test and the patch's reads read the build's records, so they come before its
        # release.
        paths = capture.changes.dirty | capture.refreshed
        if symbols.read:
            reader = BuildReader(analysis.build, NativePackQueries(analysis.build, graph, graph.link))
            view = SymbolView(reader, graph.link)
            capture.symbols_moved = symbols.unsettled(view, paths)
            if not capture.symbols_moved:
                capture.symbol_lookups = symbols.patched(view, paths)
        analysis.build.release()
        graph.link.freeze()
        return graph

    def offer_readers(self, capture: FocusedCapture, graph: NativeGraph) -> set[str]:
        """The files whose ledger lines a changed offer of the commit decides. A check that
        installs only the views it reads found them before the focus (`install_focused`); one
        that installs every view finds them here."""
        return set(capture.offer_readers(graph.link))

    @staticmethod
    def judged(capture: FocusedCapture, graph: NativeGraph) -> set[str]:
        """The modules whose edges are judged: the commit's present files, the refreshed ones and
        the offer readers."""
        assert capture.changes is not None
        module_of = {path: module for module, path in graph.modules.items()}
        readers = capture.offers.readers if capture.offers is not None else set()
        paths = capture.changes.commit | capture.refreshed | readers
        return {module_of[path] for path in paths if path in module_of}

    def package_cycles(
        self,
        key: IndexKey,
        setup: FocusedSetup,
        config: Config,
        changes: Changes,
        judged: frozenset[str],
        ledger: LedgerFile,
    ) -> PackageCycles | None:
        """The cycle rules' stale lines of this check, when the index holds pairs of the rules the
        config has."""
        relations = setup.relations
        if relations is None:
            return None
        specs = cycle_rules(config)
        if relations.get("cycles") != [spec.id for spec in specs]:
            return None
        staged = self.view.staged
        assert staged is not None

        def pack_sited() -> bool:
            """Whether a commit module defines a symbol a pack gave facts to, such as a class a
            pack reads edges from."""
            return any(named_by(name, setup.commit_modules) is not None for name in setup.symbols.facts)

        rules = {spec.id for spec in specs}
        recorded = (
            frozenset() if setup.index_at_head() else frozenset(line for line in ledger.lines if line[0] in rules)
        )
        return PackageCycles(
            self.index,
            key,
            specs,
            {path: pairs_of(found) for path, found in setup.at_heads.items()},
            frozenset(setup.guessed),
            frozenset(changes.commit),
            judged,
            frozenset(changes.stale),
            any(is_source(path) for path in staged.renamed_from),
            pack_sited,
            recorded,
        )

    def head_stale_lines(
        self, lines: Iterable[LineKey], head_stale: set[str], modules: Mapping[str, str]
    ) -> set[LineKey]:
        """The ledger lines whose rows may sit at HEAD in a commit file whose HEAD blob the index
        never judged. Counted rows sit in their source module's file, because every counted
        identity holds `src.module`; a line of a rule whose identity lacks it could sit anywhere."""
        if not head_stale:
            return set()
        rules = self.config.rules
        out: set[LineKey] = set()
        for line in lines:
            spec = rules.get(line[0])
            identity = spec.identity if spec is not None else ()
            if SRC_MODULE not in identity:
                out.add(line)
                continue
            if modules.get(line[1][identity.index(SRC_MODULE)]) in head_stale:
                out.add(line)
        return out

    def short_lines(
        self,
        lines: Mapping[LineKey, int],
        plan: FocusPlan,
        modules: Mapping[str, str],
        at_heads: Mapping[str, FileResults],
    ) -> set[LineKey]:
        """The ledger lines of the commit's files that the index counts less often at HEAD's blob
        (`at_heads`) than the ledger records. The index may have judged the file beside another
        version of a file its rows depend on, as another worktree's check does, or the line was
        stale at HEAD. The index cannot tell which, so HEAD's count is unknown: a line the staged
        code lacks too goes to the full check (`unknown_stale`)."""
        rules = self.config.rules
        out: set[LineKey] = set()
        for line, recorded in lines.items():
            spec = rules.get(line[0])
            if spec is None or not plan.served(spec) or SRC_MODULE not in spec.identity:
                continue
            found = at_heads.get(modules.get(line[1][spec.identity.index(SRC_MODULE)], ""))
            if found is not None and found.counts.get(line_text(line), 0) < recorded:
                out.add(line)
        return out

    def stale_outside(
        self, key: IndexKey, setup: FocusedSetup, ledger: LedgerFile, report: FocusedLineReport, counts: IndexCounts
    ) -> bool:
        """Whether the ledger records more of a line than the staged code has, in a file outside the
        commit, where the index cannot tell HEAD's count. The line blocks when HEAD has more of it
        than the staged code. The index's count stands for HEAD's only while the index holds the
        commit's files as HEAD has them (`index_at_head`): the first run of a commit that makes the
        line stale counts it under the commit's own change, and the retry would read it as stale at
        HEAD too.

        The staged count is the check's where it judged the line, else the index's. A line whose
        source module's file is in the commit is `head_stale_lines`' to judge, and one in a stale
        file is not judged at all: the index read that file at another blob. A deferred rule's lines
        wait for the push, but the cycle rules' (`PackageCycles.broken`)."""
        if setup.index_at_head():
            return False
        if counts.cycles is not None and counts.cycles.broken:
            return True
        settled = report.stale_split.caused | report.stale_split.moved
        stored: dict[str, dict[str, dict[str, int]]] = {}
        for line, recorded in ledger.lines.items():
            spec = self.config.rules.get(line[0])
            if spec is None or not setup.plan.served(spec) or line in settled:
                continue
            if SRC_MODULE in spec.identity:
                module = line[1][spec.identity.index(SRC_MODULE)]
                if module in setup.commit_modules or module in setup.stale_modules:
                    continue
            if line in counts.lines:
                staged = report.summary.lines.get(line, 0)
            else:
                if spec.id not in stored:
                    stored[spec.id] = self.index.rule_counts(key, spec.id)
                staged = sum(stored[spec.id].get(line_text(line), {}).values())
                staged = staged if spec.counted else min(staged, 1)
            if recorded > staged:
                return True
        return False

    def info(
        self,
        key: IndexKey,
        capture: FocusedCapture,
        changes: Changes,
        results: Mapping[str, list[FileResults]],
        plan: FocusPlan,
        deferred: set[str],
        ctx: ScopedRuleContext,
        counts: IndexCounts,
        head: Mapping[str, str],
        index_blobs: Mapping[str, str],
        head_stale: set[str],
        modules: Mapping[str, str],
        short: set[LineKey],
    ) -> FocusInfo:
        """What the check did, for `lines.focus`, and HEAD's count of each judged ledger line. A
        count is None where the index does not know it: a line with rows in a commit file whose
        HEAD blob the index never judged (`head_stale`). After a first run that built the index
        from the staged tree, that is every commit file, and the index's counts of them are the
        staged blob's, so they never stand in for HEAD's. Nor does the count of a line the index
        counts `short` of the ledger. `modules` maps each commit module to its path."""
        exposure: dict[str, int] = dict.fromkeys(sorted(deferred), 0)
        for versions in results.values():
            for rule, n in (versions[0].rows if versions else {}).items():
                if rule in exposure:
                    exposure[rule] += n
        lines = head_lines(results, head, index_blobs)
        unknown_lines = {
            line_key(text) for path in head_stale for version in results.get(path, []) for text in version.counts
        }
        unknown_lines |= self.head_stale_lines(counts.lines, head_stale, modules) | short
        totals: dict[LineKey, int | None] = {}
        for line in counts.lines:
            if line in unknown_lines:
                totals[line] = None
                continue
            totals[line] = lines.get(line, 0) + counts.others.get(line, 0) + counts.heads.get(line, 0)
        totals.update(counts.served_head)
        focus_modules, edges = ctx.counters()
        unrefreshed = changes.stale - capture.refreshed
        staged = self.view.staged
        assert staged is not None
        renamed = renamed_lines(results, head, index_blobs, staged.renamed_from)
        return FocusInfo(
            index=key.short,
            commit_files=len(changes.commit),
            dirty=len(changes.dirty),
            refreshed=len(capture.refreshed),
            refresh_rounds=capture.rounds,
            refresh_capped=capture.capped,
            stale_files=len(changes.stale),
            stale_reads=sorted(capture.stale_reads),
            head_stale=sorted(head_stale),
            deferred=exposure,
            deferred_reasons=plan.deferred(),
            pack_attr_gaps=plan.gaps,
            focus_modules=focus_modules,
            edges_judged=edges,
            stale_modules={module: path for module, path in capture.stale_modules.items() if path in unrefreshed},
            head_totals=totals,
            stale_lines=set(counts.stale_lines),
            renamed_lines=renamed,
        )

    def staged_policy(self, inputs: Any) -> StagedPolicy:
        """What the commit stages of the ledger and the exceptions file, read once per check: the
        check's ledger and exceptions file never change."""
        if self.staged_changes is None:
            self.staged_changes = self.commands.staged_policy(
                self.config, self.view.staged, inputs.ledger, inputs.exceptions
            )
        return self.staged_changes

    def head_ledger(self, ledger: LedgerFile) -> LedgerFile | None:
        """HEAD's ledger under the staged policy, as the full hook reads it, read once per check."""
        if self.head_ledgers is None:
            self.head_ledgers = (
                self.commands.check_head(self.config, ledger, self.tree, self.view.staged, self.policy_paths),
            )
        return self.head_ledgers[0]

    def line_report(
        self,
        summary: Any,
        files_root: Any,
        attributed: Attributed,
        inputs: Any,
        info: FocusInfo,
        head_ledger: LedgerFile | None,
    ) -> FocusedLineReport:
        commands = self.commands
        staged = self.view.staged
        assert staged is not None
        grown = commands.ledger_growth(head_ledger, inputs.ledger, frozenset())
        changes = self.staged_policy(inputs)
        owners = ReadTimeOwners(
            PolicyFiles(self.config).anchored(self.policy_root, self.repo), summary.modules, files_root
        )
        return FocusedLineReport(
            summary,
            owners,
            commands.runner.today,
            Policy.of(self.config, CONFIG_FILE),
            self.view,
            attributed,
            grown,
            frozenset(),
            None,
            staged,
            lambda: None,
            changes,
            False,
            heads=lambda: IndexHeads(info.head_totals, frozenset(info.renamed_lines)),
            stale_reads=IndexStaleReads(info.stale_modules, frozenset(info.stale_lines)),
            focus=info,
        )

    def publish(self, report: FocusedLineReport) -> int:
        self.view.publish(report.hook_json if self.view.hook_file else report.to_json, report.render)
        code = report.exit_code()
        self.published = code
        return code

    def moves_decide(
        self,
        report: FocusedLineReport,
        head_ledger: LedgerFile | None,
        counts: IndexCounts,
        key: IndexKey,
        stale_modules: Mapping[str, str],
    ) -> tuple[str, frozenset[str]]:
        """Why the full hook's moved lines could change this verdict, or "" when they cannot, and
        the stale files whose refresh could settle it. Moved lines only take blocks away: a new
        finding on a moved line, a dropped ledger line it uncovers and ledger growth on one do not
        block. The index cannot compute them, so such a commit goes to the full check:
        - with a renamed source file, move admission reads couplings and core symbols of HEAD's
          tree;
        - a staged ledger line that grows or uncovers a finding can also move by export
          admission, which reads the witnesses of every file;
        - else a blocking finding's line moves only when HEAD's ledger over-records another line
          that pays for it (`over_recorded`). When only stale files leave that in doubt, refreshing
          them gives exact counts."""
        findings = report.findings
        keys = [finding.key for finding in findings.blocking]
        if head_ledger is None or not (keys or findings.uncovered or report.grown):
            return "", frozenset()
        if any(is_source(path) for path in report.staged.renamed_from):
            return "a renamed file and a row that blocks", frozenset()
        if findings.uncovered or report.grown:
            return "a staged ledger line that blocks", frozenset()
        slack, doubted = self.over_recorded(keys, head_ledger, report.summary.lines, counts, key, stale_modules)
        if slack:
            return "an over-recorded ledger line beside a row that blocks", frozenset()
        if doubted:
            return "a stale payer of a row that blocks", doubted
        return "", frozenset()

    def over_recorded(
        self,
        keys: list[LineKey],
        head_ledger: LedgerFile,
        lines: Mapping[LineKey, int],
        counts: IndexCounts,
        key: IndexKey,
        stale_modules: Mapping[str, str],
    ) -> tuple[bool, frozenset[str]]:
        """Whether a line of HEAD's ledger that could pay for the growth of `keys` counts more than
        the staged code has (`payers`), and the stale files that leave a payer's count in doubt.
        The full hook's growth sums run per growth key, so a blocking line moves only when some
        other line of its growth key is over-recorded. A line's staged count is the focused
        scan's, else the index's rows outside the commit and the stale files. A payer above that
        count with rows in a stale file, or whose source module's file is stale, is a doubt, not
        an over-record: the index read that file at another blob. Counted rows sit in their source
        module's file, because every counted identity holds `src.module`. A stored count that can
        be too high (`IndexCounts.pack_read`) hides an over-record, so such a payer counts as one."""
        rules = self.config.rules
        growth: dict[str, GrowthColumns | None] = {}
        identities: dict[str, tuple[str, ...]] = {}
        for rule in {line[0] for line in keys}:
            spec = rules.get(rule)
            if spec is None:
                continue
            identities[rule] = spec.identity
            growth[rule] = growth_columns(spec.identity, spec.growth_key) if spec.ledger and spec.identity else None
        candidates = payers(keys, head_ledger, growth, identities)
        unjudged = [line for line in candidates if line not in counts.lines]
        stored = self.index.counts(key, [line_text(line) for line in unjudged])
        slack = False
        doubted: set[str] = set()
        for line in sorted(candidates):
            if line in counts.stale_lines:
                doubted |= counts.stale_paths[line]
                continue
            stale: set[str] = set()
            if line in counts.lines:
                staged = lines.get(line, 0)
            else:
                found = stored.get(line_text(line), {})
                staged = sum(n for path, n in found.items() if path not in counts.commit | counts.stale)
                stale = {path for path in found if path in counts.stale and path not in counts.commit}
            identity = identities.get(line[0], ())
            if SRC_MODULE in identity:
                source = stale_modules.get(line[1][identity.index(SRC_MODULE)])
                if source is not None and source not in counts.commit:
                    stale.add(source)
            spec = rules.get(line[0])
            if spec is not None and not spec.counted:
                staged = min(staged, 1)
            too_high = line[0] in counts.pack_read and line not in counts.lines
            if head_ledger.lines[line] <= staged and not too_high:
                continue
            if stale:
                doubted |= stale
            else:
                slack = True
        return slack, frozenset(doubted)

    def full_check(self, reason: str, error: str = "") -> int:
        """The full check of the commit, for a verdict the index cannot give, linked from a
        stored root within reach when there is one (`Commands.root_reader`). The index is not
        patched: the next check links the commit's files again. `error`, when one sent the check
        here, goes into `lines.focus`."""
        focus = {"mode": FULL, "reason": reason}
        if error:
            focus["error"] = error
        view = dataclasses.replace(self.view, focus=focus)
        reader = self.commands.root_reader(self.tree)
        if reader is None:
            return self.check_tree(view)
        # A stored candidate that fails to read runs the check again, cold; nothing is printed
        # before the run is judged (`Capture.evaluate`).
        return reader.evaluate(lambda: self.check_tree(view, reader))

    def check_tree(self, view: View, capture: Capture | None = None) -> int:
        """`Commands.check_tree` of the staged tree as the hook asks for it; with a first run's
        `capture`, a run that records its link and builds the index; with a reader's, a full
        check that links from a stored root and records nothing."""
        return self.commands.check_tree(
            self.policy_root,
            self.config,
            self.tree,
            True,
            False,
            False,
            False,
            view,
            False,
            "",
            self.policy_paths,
            capture,
        )

    # ── the patch ──

    def patch(
        self,
        key: IndexKey,
        parent: bytes,
        capture: FocusedCapture,
        graph: NativeGraph,
        result: RunResult,
        summary: Any,
        changes: Changes,
        results: Mapping[str, list[FileResults]],
        judged: set[str],
        plan: FocusPlan,
        ctx: ScopedRuleContext,
        relations: PatchRelations,
    ) -> str:
        """Section 7. Returns what became of the index, for `lines.focus.patch`: "written", "gave
        up: <why>" when another check moved the index or held a store's write lock, or the change
        store turned the new root down (such as for its capacity), or "error: <type>". Never fails
        the check: after a patch that gives up or fails, the next check reads the index as it is
        and links the commit's files again."""
        work = capture.work or {}
        selection = set(work.get("executed", []))
        snap = capture.inputs
        assert snap is not None
        try:
            # Before the change store moves: a lazy part that fails to encode leaves both stores as
            # they were.
            lazy = self.lazy_patch(capture, graph, ctx)
            # The index's write lock comes first, so a patch that cannot take it in time, or that lost
            # the race to another check, leaves both stores as they were (`FocusedIndex.patching`).
            with self.index.patching() as sidecar:
                if not self.index.holds(sidecar, key, parent):
                    return "gave up: another check moved the index"
                with connect(change_store()) as db:
                    blobs = {path: snap.blobs[path] for path in selection if path in snap.blobs}
                    overlay = delta_overlay(
                        db,
                        key.identity,
                        work.get("parent_digest"),
                        "the index root changed during the check",
                        graph.link,
                        selection,
                        blobs,
                        capture.listing_delta,
                        work,
                    )
                    stats: dict[str, Any] = {}
                    # Every index of the clone keeps its row under the clone, one per policy: a
                    # count bound would make them evict each other in turn, and an index whose row
                    # is gone costs its next check a first run. The sidecar's idle prune drops the
                    # row with its index, and byte pressure still evicts the oldest root.
                    publish(db, key.identity, overlay, key.repository, protected=key.identity, stats=stats, bound=False)
                root = root_digest(overlay.directory)
                blobs_after = changes.refreshed(capture.refreshed, capture.staged)
                module_paths_of = graph.modules
                written_paths = {module_paths_of[module] for module in judged if module in module_paths_of}
                written_paths -= relations.unwritten
                core_count = graph.link.core_count()
                fresh = file_results(
                    result, module_paths_of, blobs_after, summary.incomplete, core_count, written_paths
                )
                stored = self.index.results(key, written_paths)
                old = {path: versions[0] for path, versions in stored.items() if versions}
                deferred = set(plan.deferred())
                written = {path: merged(found, old.get(path), deferred) for path, found in fresh.items()}
                for path in written.keys() - changes.commit:
                    written[path] = with_pack_counts(written[path], old.get(path), plan, self.config)
                if relations.held:
                    module_of = ctx.native.path_to_module
                    records = records_of(graph.link, sorted(module_of[path] for path in written if path in module_of))
                    written_relations(written, old, records, module_of, relations.cycles)
                dropped = {path for path in changes.commit if path not in blobs_after}
                # A commit file whose index blob holds no stored results keeps that blob as a
                # version with none: the index judged it, and a retry of a blocked commit reads
                # it as HEAD's.
                replaced: dict[str, str] = {}
                for path in sorted(changes.commit & written.keys()):
                    blob = relations.index_blobs.get(path)
                    if blob is None or blob == blobs_after.get(path):
                        continue
                    if all(version.blob != blob for version in stored.get(path, [])):
                        replaced[path] = blob
                with self.index.whole():
                    self.index.patch(
                        sidecar,
                        key,
                        parent,
                        root,
                        blobs_after,
                        written,
                        dropped,
                        lazy,
                        replaced,
                        capture.symbol_lookups,
                    )
        except EXITS:
            raise
        except BaseException as error:  # noqa: BLE001 - a native panic too: a failed patch never fails the check
            # The index stays as it was, or holds a root the index meta does not name, which
            # `missing` reads as a torn patch and rebuilds.
            return patch_outcome(error)
        return "written"
