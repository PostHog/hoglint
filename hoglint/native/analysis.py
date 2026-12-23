"""Snapshot to native Graph: list the snapshot's blobs, read or extract their facts, link in Rust.

The facts of a blob are cached under (facts id, blob oid) in the fact database, so a warm run
reads one database and no source at all. Packs read them through `NativeBuild`.
"""

from __future__ import annotations

import os
import json
import time
from dataclasses import dataclass, field
from hashlib import sha256
from typing import ClassVar

from hoglint.core.analysis import AnalysisOptions, registered_needs
from hoglint.core.catalog import core_edge_kinds, core_fact_kinds
from hoglint.core.discovery import Discovery, Inventory
from hoglint.core.work import count
from hoglint.facts import FactNeeds, SitePackagesFiles
from hoglint.native import bridge
from hoglint.native.answer_store import EXITS
from hoglint.native.build import NativeBuild, NativeStore
from hoglint.native.config import link_config
from hoglint.native.factdb import FactDatabase
from hoglint.native.graph import NativeGraph
from hoglint.native.snapshot import BlobSnapshot
from hoglint.plugins import REGISTRY, ProducerFailure
from hoglint.project_python import ProjectPython

SNAPSHOT_PRODUCER = "snapshot"
# The threads a staged run (pre-commit) takes: not every core, because it runs beside other hooks
# and other commits (D6, D250).
STAGED_THREADS = 4
# The facts of a third-party file: what module tables and class ancestry read, and the binding
# counts that tell a setting a framework's defaults bind once (a pack's setting loads).
LITE_KINDS = ("imports", "defs", "assigns", "binds")


@dataclass(frozen=False)
class NativeAnalysisResult:
    """What a run of one snapshot gives: its inventory, the link's store and build, the graph,
    and the seconds of each phase."""

    inventory: Inventory
    store: NativeStore
    build: NativeBuild
    graph: NativeGraph
    timings: dict[str, float] = field(default_factory=dict)


class NativeAnalysis:
    # A seam for the change core's tests: on, a recorded run links only the files that changed
    # since the nearest root it recorded before (`partial`). No product path turns it on yet.
    PARTIAL: ClassVar[bool] = False

    def __init__(self, options: AnalysisOptions) -> None:
        self.options = options

    def first_party(self, inventory: Inventory) -> tuple[str, ...]:
        config = self.options.config
        if config.first_party:
            return config.first_party
        names = bridge.load().module_names(list(config.source_roots), list(inventory.files))
        heads = {name.split(".")[0] for name in names}
        return tuple(sorted(head for head in heads if head.isidentifier()))

    def needs(self) -> FactNeeds:
        config = self.options.config
        core = FactNeeds(
            kinds=core_fact_kinds(config),
            watch_callees=frozenset(config.watched_callee_names()),
            watch_aliased=frozenset((*config.dynamic_loaders, *config.patch_aliases)),
        )
        return core | (self.options.needs if self.options.needs is not None else registered_needs())

    def threads(self) -> int:
        """Worker threads for extraction and the link: HOGLINT_THREADS, else four for a staged run
        (pre-commit) and the baseline it starts, else every core (0). Output is the same at any
        thread count."""
        override = os.environ.get("HOGLINT_THREADS")
        if override:
            return int(override)
        return STAGED_THREADS if self.options.staged else 0

    def fact_database(self, facts_id: str, layout: int) -> FactDatabase | None:
        """The fact database of this build, pruned on the first run of the day; None without a
        cache, or when the cache is not usable (logged once)."""
        if self.options.cache_dir is None:
            return None
        database = FactDatabase(self.options.cache_dir, facts_id, layout)
        return database if database.open_for_run(stores=self.options.stores) else None

    def blob_snapshot(self) -> BlobSnapshot:
        if self.options.tree:
            return BlobSnapshot.tree(self.options.repo, self.options.tree, self.options.listing)
        if self.options.staged:
            return BlobSnapshot.index(self.options.repo)
        return BlobSnapshot.worktree(self.options.repo)

    def extract_options(self, inventory: Inventory) -> str:
        needs = self.needs()
        return json.dumps(
            {
                "first_party": list(self.first_party(inventory)),
                "kinds": sorted(needs.kinds),
                "watch_callees": sorted(needs.watch_callees),
                "watch_prefixes": sorted(needs.watch_prefixes),
                "watch_keys": sorted(needs.watch_keys),
                "watch_hooks": sorted(needs.watch_hooks),
                "watch_aliased": sorted(needs.watch_aliased),
                "watch_mentions": sorted(needs.watch_mentions),
                "lite_kinds": list(LITE_KINDS),
            }
        )

    @staticmethod
    def conflict_failure(conflicts: list[str]) -> ProducerFailure:
        """Conflict entries in the index: the code under check is not decided, so every rule that
        reads edges is incomplete."""
        kinds = set(core_edge_kinds())
        kinds |= {kind for pack in REGISTRY.packs.values() for kind in pack.edge_kinds}
        more = f" and {len(conflicts) - 1} more" if len(conflicts) > 1 else ""
        return ProducerFailure(f"the index holds merge conflicts: {conflicts[0]}{more}", frozenset(kinds))

    def run(self) -> NativeAnalysisResult:
        timings: dict[str, float] = {}
        config = self.options.config
        started = time.perf_counter()
        snapshot = self.blob_snapshot()
        external = SitePackagesFiles.of(config.external_packages)
        site = ProjectPython.current().purelib
        inventory = Discovery(config).run(snapshot)
        timings["snapshot"] = time.perf_counter() - started
        started = time.perf_counter()
        native = bridge.load()
        blobs = [(path, *snapshot.blobs[path]) for path in inventory.files]
        database = self.fact_database(native.FACTS_ID, native.FACT_LAYOUT)
        options = self.extract_options(inventory)
        linking = link_config(config, inventory.analyzed, external, self.options.stores.trace_on())
        active = self.options.capture
        recording = active is not None and active.records(self.options.tree, self.options.stores)
        linking["record"] = recording
        arguments = (
            str(self.options.repo),
            blobs,
            [(record, str(site / inside)) for record, inside in external.items()],
            options,
            json.dumps(linking),
            str(database.path) if database is not None else None,
            self.threads(),
        )
        recover = self.options.facts.recover
        if recording and active is not None:
            from hoglint.native.changes import LinkInputs, NoRoot  # noqa: PLC0415 - recording only

            active.inputs = LinkInputs(
                self.options.repo,
                self.options.tree,
                {p: oid for p, oid, _ in blobs},
                snapshot.links,
                list(config.source_roots),
                options,
                str(database.path) if database else None,
                sha256(
                    json.dumps(
                        {key: value for key, value in linking.items() if key != "analyzed"},
                        sort_keys=True,
                    ).encode()
                ).hexdigest(),
            )

            # Why the link from a root failed. The cold link runs after the `except` block, because
            # until that block ends the traceback holds the failed link's frames: after a miss
            # that comes late (past a link round), they hold that round's whole link.
            fallback: str | None = None
            no_root = False
            try:
                link, (hits, extracted) = active.link_stored(
                    native, arguments, recover, list(inventory.analyzed), self.PARTIAL
                )
            except EXITS:
                raise
            except BaseException as error:  # a native panic must also fall back
                active.repair = active.repair or active.damage() is not None
                # The failed link must not stay alive beside the cold one.
                active.damage_link = None
                active.close_candidates()
                if not active.cold_fallback:
                    raise
                fallback = str(error)
                no_root = isinstance(error, NoRoot)
            if fallback is not None:
                if active.work is not None:
                    active.work["fallback"] = fallback
                    active.work.setdefault("full_path", "cold" if no_root else "repair")
                if not active.publish:
                    # Nothing publishes this link, so the cold one records nothing.
                    linking["record"] = False
                    arguments = (*arguments[:4], json.dumps(linking), *arguments[5:])
                link, (hits, extracted) = native.link_blobs(*arguments, recover=recover)
        else:
            link, (hits, extracted) = native.link_blobs(*arguments, recover=recover)
        timings["link"] = time.perf_counter() - started
        timings.update({f"link.{name}": seconds for name, seconds in link.timings()})
        columns = link.consumer_reads()[0]
        count(
            "facts_loaded", link.link_counts()[1] if columns or link.sparse_consumers() else len(blobs) + len(external)
        )
        timings["facts.cached"] = hits
        timings["facts.extracted"] = extracted
        if (
            recording
            and not link.sparse_consumers()
            and active is not None
            and active.publish
            and (active.work is None or "executed" not in active.work or "fallback" in active.work)
        ):
            link.prepare_queries()
        if self.options.needs is not None:
            link.release_kinds(sorted(self.options.needs.kinds))
        started = time.perf_counter()
        graph = NativeGraph(link, {})
        build = NativeBuild(config, link, external, graph.core.maker, f"{native.FACTS_ID}\0{options}")
        graph.modules = build.index.repo_modules
        if snapshot.conflicts:
            graph.failed_producers[SNAPSHOT_PRODUCER] = self.conflict_failure(snapshot.conflicts)
        timings["graph"] = time.perf_counter() - started
        return NativeAnalysisResult(inventory, build.store, build, graph, timings)
