"""The graph source of a run: the packs and config of `GraphSource`, the graph from the Rust link."""

from __future__ import annotations

import gc
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hoglint.config import Config
from hoglint.core.analysis import AnalysisOptions
from hoglint.core.memo import OFF, TRACE, PackMemo, digest
from hoglint.core.reader import BuildReader
from hoglint.core.work import count, verifying
from hoglint.ledger.cache import PACKS
from hoglint.ledger.envelope import ConfigInputs
from hoglint.ledger.store import cache_root
from hoglint.model import Graph
from hoglint.native.analysis import NativeAnalysis
from hoglint.native.build import NativeBuild
from hoglint.native.graph import NativeGraph, NativeSink
from hoglint.native.memo_store import MemoStore, engine_id
from hoglint.native.queries import NativePackQueries
from hoglint.plugins import Pack
from hoglint.project_python import ProjectPython
from hoglint.source import DirectoryPackStore, GraphSource, PackPolicies, PolicyFile, active_packs, run_packs

if TYPE_CHECKING:
    from hoglint.native.changes import Capture


class StepReleasingSink(NativeSink):
    """A NativeSink that drops the records each producer step decoded once the step ends, so
    the decoded records of every step are not held at once."""

    def __init__(self, graph: NativeGraph, build: NativeBuild) -> None:
        super().__init__(graph)
        self.build = build

    def step_ended(self) -> None:
        self.build.forget_decoded()


class NativeGraphSource(GraphSource):
    def build_fresh(
        self,
        code_root: Path,
        config: Config,
        policies: PackPolicies,
        staged: bool,
        tree: str = "",
        capture: Capture | None = None,
    ) -> Graph:
        packs = active_packs(config)
        work = Path(tempfile.mkdtemp(dir=self.work_dir))
        options = AnalysisOptions(
            repo=code_root,
            config=self.core_config(config),
            work_dir=work,
            staged=staged,
            needs=self.fact_needs(packs),
            tree=tree,
            listing=self.listings.tree(code_root, tree) if tree else None,
            stores=self.stores,
            facts=self.facts,
            capture=capture,
        )
        analysis = NativeAnalysis(options).run()
        graph = analysis.graph
        build = analysis.build
        # The capture's rule answers serve only a build of its own tree.
        active = capture if tree and capture is not None and capture.tree == tree else None
        memo = self.pack_memo(options, build, self.memo_config(config, packs, policies))
        try:
            if memo is not None:
                build.trace_with(memo.tracer)
            queries = NativePackQueries(build, graph, graph.link)
            if active is not None and active.records(tree, self.stores):
                # Rule images replay stored rule answers through a second implementation of the
                # verdict (`overlays`, restored rows), so they stay behind the change core's
                # test seam: a first run, a hand-off and every other full check judge their rules
                # the one way main's full check does, and no cache state picks between two codes
                # that compute the same rows.
                if active.publish and NativeAnalysis.PARTIAL:
                    from hoglint.rules.rule_store import RuleImages  # noqa: PLC0415 - load only for staged changes

                    active.images = RuleImages(
                        DirectoryPackStore(cache_root() / "answers" / "rules", self.stores),
                        engine_id(),
                        verifying.get(),
                    )
                    queries.base = active.rule_base()
                    queries.images = active.images
                if active.candidate_link is graph.link:
                    key = self.key(code_root, config, staged, tree)
                    core = self.core_key(code_root, config, staged, tree)

                    def invalidate() -> None:
                        if self.cache.get(key) is graph:
                            del self.cache[key]
                        if self.cores.get(core) is graph:
                            del self.cores[core]

                    active.invalidate = invalidate
            reader = BuildReader(build, queries, memo)
            store = DirectoryPackStore(cache_root() / PACKS, self.stores)
            run_packs(packs, reader, StepReleasingSink(graph, build), policies, store)
            try:
                graph.link.check_consumers()
            except ValueError as error:
                # A deferred read failed. Do not publish this attempt's memo.
                if not graph.link.sparse_consumers():
                    raise
                from hoglint.native.answer_store import Damage  # noqa: PLC0415 - a failed lazy read only

                raise Damage(f"candidate section unavailable: {error}") from error
            if memo is not None:
                memo.flush()
            if graph.link.sparse_consumers():
                count("facts_loaded", graph.link.consumer_reads()[3])
                count("sparse_db_opens", graph.link.sparse_db_opens())
            count("discovery_batch", graph.link.discovery_batch())
            count("import_probes", graph.link.import_probes())
            self.after_packs(active, build, graph)
        finally:
            # Batch mode disables cyclic collection. A SQLite transaction
            # alone would leave the connection open across live builds.
            if memo is not None and isinstance(memo.store, MemoStore):
                memo.store.close()
            build.release()
        # The last pack output is applied: from here on the rules read the link, and nothing
        # writes into it (D253).
        graph.link.freeze()
        if active is not None and active.records(tree, self.stores):
            from hoglint.rules.rule_store import RuleImage  # noqa: PLC0415 - load only for staged changes

            if base := active.rule_base():
                image = RuleImage(b"frozen writers", [-7], active.images)
                image.save_from(graph.link.emit_changes(base, image.page))
        return graph

    @staticmethod
    def after_packs(active: Capture | None, build: NativeBuild, graph: NativeGraph) -> None:
        """What the capture's caller reads of the build before it releases its records
        (`Capture.after_packs`), through a reader with no pack memo: no pack step reads it."""
        if active is None or active.after_packs is None:
            return
        active.after_packs(BuildReader(build, NativePackQueries(build, graph, graph.link)), graph.link)

    def build_core(self, code_root: Path, config: Config, tree: str = "") -> Graph:
        """Core's edges of one snapshot. No pack produces, so no pack reads a provider or a policy
        file; the packs' path modules still shape core's edges. The facts are extracted as a full
        build extracts them, so a check's cached facts serve this build and the other way round.
        A graph of the snapshot this source already built with the same core serves instead, with
        no second discovery and link."""
        built = self.built_core(code_root, config, tree)
        if built is not None:
            return built
        work = Path(tempfile.mkdtemp(dir=self.work_dir))
        needs = self.fact_needs(active_packs(config))
        options = AnalysisOptions(
            repo=code_root,
            config=self.core_config(config),
            work_dir=work,
            needs=needs,
            tree=tree,
            listing=self.listings.tree(code_root, tree) if tree else None,
            stores=self.stores,
            facts=self.facts,
        )
        analysis = NativeAnalysis(options).run()
        analysis.build.release()
        return analysis.graph

    @staticmethod
    def policy_digests(section: Mapping[str, Any], files: Mapping[str, PolicyFile]) -> dict[str, Any]:
        """A pack's section with each policy file named by the digest of the bytes the pack reads
        (`PolicyFile`). The path may name a new scratch copy each run, and a relative one names a
        file of the snapshot, not of the working directory."""
        own = dict(section)
        for key, file in files.items():
            if file.error is not None:
                # The pack fails on the same error, so no item runs.
                return {**dict(section), "unreadable": type(file.error).__name__}
            own[key] = digest(file.data)
        return own

    def memo_config(self, config: Config, packs: list[tuple[Pack, Mapping[str, Any]]], policies: PackPolicies) -> str:
        """The config as the pack memo keys on it: the config inputs `GraphSource.key` holds
        (`ConfigInputs`), with each pack's policy files by the bytes the pack reads
        (`policy_digests`)."""
        inputs = ConfigInputs.of(config)
        sections = dict(inputs.sections)
        for pack, section in packs:
            sections[pack.name] = self.policy_digests(section, policies[pack.name])
        return inputs.key(sections)

    def pack_memo(self, options: AnalysisOptions, build: NativeBuild, config_key: str) -> PackMemo | None:
        """The run's pack memo (hoglint/core/memo.py), keyed by every input outside the snapshot
        that a pack item depends on: the engine, the extractor and its options, the config, the
        third-party files and the first-party roots. None when it is switched off."""
        mode = self.stores.memo_mode()
        if mode == OFF:
            return None
        policy = digest(
            [
                engine_id(),
                build.extracted_by,
                config_key,
                sorted(build.external.items()),
                sorted(build.first_party.roots),
                # The interpreter that runs the packs' code, and the builtins the link read: the
                # project's Python may be another one.
                sys.version,
                ProjectPython.current().builtins,
            ]
        )
        store = None
        if mode != TRACE and options.cache_dir is not None:
            store = MemoStore(options.cache_dir.parent, engine_id(), self.stores)
        # Staged pack subscriptions serve the builds that link with a capture and gain from them:
        # one that publishes, whose subscriptions the hand-offs after it read, and a hand-off that
        # linked from a stored root, where they skip the pack steps no changed input reaches. A
        # hand-off the bound sent cold links as a plain full check does, and on a cold link the
        # subscription steps cost more than frames do. Subscription steps store item frames too
        # (`PackMemo.end_step`), so every other build reuses pack outputs through frames alone, as
        # main does, and pays no subscription writes.
        capture = options.capture
        subscribed = capture is not None and (capture.publish or capture.linked_from_root())
        return PackMemo(
            store,
            policy,
            self.stores.memo_stats(),
            self.stores.memo_drop(),
            staged=options.staged and subscribed and self.stores.on("changes"),
            threads=NativeAnalysis(options).threads(),
        )


def batch_mode() -> None:
    """A run is one batch: it builds millions of short-lived objects (decoded facts, edges) and
    frees them at exit. The cyclic collector would rescan them over and over, about 40% of a run,
    so it stays off, and an object in a reference cycle stays until a caller collects. A judged
    rule context sits in cycles with its graph (the labeler and the context name each other, and
    so do each rule and the context), so code that links again in the same process collects once
    before it does: `Baselines.resolve` and `evaluate_and_store`, and the quick check before a
    hand-off and between its two passes."""
    gc.disable()
