"""Builds the Graph of one code root under one config: core edges first, then each active pack.

A pack is active when the config has a table under the pack's name. Packs run in the order of
`[vocabulary] sections`, which follows the extends chain. A pack that raises is a failed producer:
every edge kind it may emit goes incomplete in the rules that read it.
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hoglint.config import Config
from hoglint.config.model import snapshot_path
from hoglint.facts import FACT_KINDS, FactNeeds
from hoglint.ledger.cache import RunStores
from hoglint.ledger.envelope import ConfigInputs
from hoglint.ledger.listing import Listing, TreeListing, WorktreeListing
from hoglint.model import Graph
from hoglint.plugins import REGISTRY, Pack, PackReader, PackSink, ProducerFailure

if TYPE_CHECKING:
    from hoglint.core.config import CoreConfig


def active_packs(config: Config) -> list[tuple[Pack, Mapping[str, Any]]]:
    out = []
    for name in config.pack_sections:
        section = config.sections.get(name)
        pack = REGISTRY.packs.get(name)
        if pack is not None and isinstance(section, dict):
            out.append((pack, section))
    return out


class PackRoot:
    """A directory of one pack's own: it holds exactly the policy files the pack's
    `policy_file_keys` name, and the pack's section names those copies. A path under the code
    root is written from the run's snapshot (`listing`), as every other input of the run is; an
    absolute path, which `PolicyFiles.anchored` makes for a policy root of its own, is copied as
    it is. A pack that reads any other file finds nothing there, so it fails instead of reading
    the working tree."""

    def __init__(self, pack: Pack, section: Mapping[str, Any], listing: Listing, directory: Path) -> None:
        self.pack = pack
        self.section = section
        self.listing = listing
        self.directory = directory

    def copy(self, key: str, value: str, known: Mapping[str, bytes]) -> Path:
        """Writes the policy file `value` names under the directory; returns the copy's path
        relative to it. `known` holds the bytes of the pack's policy files read from blobs."""
        if Path(value).is_absolute():
            copy = Path(key) / Path(value).name
            (self.directory / key).mkdir(parents=True, exist_ok=True)
            shutil.copyfile(value, self.directory / copy)
            return copy
        path = snapshot_path(value)
        if path not in self.listing.modes or self.listing.write(self.directory / key, [path], known):
            raise FileNotFoundError(f"{value}: the snapshot holds no file there that hoglint can read")
        return Path(key) / path

    def section_of_copies(self) -> dict[str, Any]:
        """The section with each policy file key naming the file's copy, relative to the directory."""
        out = dict(self.section)
        named: dict[str, str] = {}
        for key in getattr(self.pack, "policy_file_keys", ()):
            value = self.section.get(key)
            if isinstance(value, str) and value:
                named[key] = value
        relative = [snapshot_path(value) for value in named.values() if not Path(value).is_absolute()]
        known = self.listing.read(relative)
        for key, value in named.items():
            out[key] = self.copy(key, value, known).as_posix()
        return out


def run_packs(
    packs: list[tuple[Pack, Mapping[str, Any]]], reader: PackReader, sink: PackSink, listing: Listing
) -> None:
    """Each active pack in order, into one sink, each reading through a root of its own (see
    `PackRoot`); `listing` is the run's snapshot, which the policy's relative paths name. A pack
    that raises, or whose policy file is missing, is a failed producer."""
    for pack, section in packs:
        with tempfile.TemporaryDirectory(prefix=f"pack-{pack.name}-") as scratch:
            directory = Path(scratch)
            try:
                own = PackRoot(pack, section, listing, directory).section_of_copies()
                pack.produce(own, reader, sink, directory)
            except Exception as error:  # noqa: BLE001 - a failed pack makes its rules incomplete, never clean
                reason = f"{type(error).__name__}: {error}"
                sink.fail(pack.name, ProducerFailure(reason, frozenset(pack.edge_kinds | pack.refined_kinds)))


class GraphSource:
    """Builds and caches one Graph per (code root, staged or git tree, config sections). A subclass
    builds it (`hoglint.native.source.NativeGraphSource`).

    `tree` names a git tree whose blobs are the code, read by id with no checkout. `stores` are
    the run's stores (`RunStores.current` by default)."""

    def __init__(self, work_dir: Path, stores: RunStores | None = None) -> None:
        self.work_dir = work_dir
        self.stores = stores or RunStores.current()
        self.cache: dict[tuple[str, str], Graph] = {}
        # The same graphs by what their core reads (`core_key`): `build_core` reuses one, as the
        # packs a full build runs add edges and symbol facts but no core symbol or module.
        self.cores: dict[tuple[str, CoreConfig, FactNeeds], Graph] = {}

    @staticmethod
    def listing_of(code_root: Path, tree: str = "") -> Listing:
        """The snapshot a build reads: the git tree, or the working tree as git sees it (D40)."""
        return TreeListing.of(code_root, tree) if tree else WorktreeListing.of(code_root)

    @staticmethod
    def key(code_root: Path, config: Config, staged: bool, tree: str = "") -> tuple[str, str]:
        """The snapshot, and the config inputs outside it (`ConfigInputs`): the contract and export
        surfaces come from [exports] and [shapes] and change what core produces."""
        snapshot = f":tree={tree}" if tree else ":staged" if staged else ""
        return f"{code_root}{snapshot}", ConfigInputs.of(config).key()

    def build(self, code_root: Path, config: Config, staged: bool = False, tree: str = "") -> Graph:
        key = self.key(code_root, config, staged, tree)
        if key not in self.cache:
            self.cache[key] = self.build_fresh(code_root, config, staged, tree)
            self.cores[self.core_key(code_root, config, staged, tree)] = self.cache[key]
        return self.cache[key]

    def core_key(
        self, code_root: Path, config: Config, staged: bool = False, tree: str = ""
    ) -> tuple[str, CoreConfig, FactNeeds]:
        """What a build's core reads: the snapshot, the core config and the facts extracted. A git
        tree is the same snapshot whichever clone reads it; the working tree is its root's."""
        snapshot = f"tree={tree}" if tree else f"{code_root}:staged" if staged else str(code_root)
        return snapshot, self.core_config(config), self.fact_needs(active_packs(config))

    def built_core(self, code_root: Path, config: Config, tree: str = "") -> Graph | None:
        """A graph this source already built whose core is what `build_core` would link, or None."""
        return self.cores.get(self.core_key(code_root, config, tree=tree))

    @staticmethod
    def core_config(config: Config) -> CoreConfig:
        return ConfigInputs.of(config).core

    @staticmethod
    def fact_needs(packs: list[tuple[Pack, Mapping[str, Any]]]) -> FactNeeds:
        """The union of what the active packs need extracted. A pack that does not say needs every
        fact kind and every watch list a registered pack declares."""
        # The extractor stack loads only when a graph is built.
        from hoglint.core.analysis import registered_needs  # noqa: PLC0415

        needs = FactNeeds()
        for pack, section in packs:
            declare = getattr(pack, "fact_needs", None)
            wanted = declare(section) if declare is not None else FactNeeds(kinds=FACT_KINDS) | registered_needs()
            needs = needs | wanted
        return needs

    def build_fresh(self, code_root: Path, config: Config, staged: bool, tree: str = "") -> Graph:
        """The graph of one snapshot: `NativeGraphSource` links it in Rust."""
        raise NotImplementedError

    def build_core(self, code_root: Path, config: Config, tree: str = "") -> Graph:
        """The graph of one snapshot with core's edges only: no pack runs. `NativeGraphSource`
        links it in Rust."""
        raise NotImplementedError
