"""Builds the Graph of one code root under one config: core edges first, then each active pack.

A pack is active when the config has a table under the pack's name. Packs run in the order of
`[vocabulary] sections`, which follows the extends chain. A pack that raises is a failed producer:
every edge kind it may emit goes incomplete in the rules that read it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hoglint.config import Config
from hoglint.config.model import snapshot_path
from hoglint.core.analysis import FactSource
from hoglint.facts import FACT_KINDS, FactNeeds
from hoglint.ledger.cache import PACKS_STORE, RunStores
from hoglint.ledger.envelope import ConfigInputs
from hoglint.ledger.listing import Listing, Listings
from hoglint.ledger.scan import write_atomic
from hoglint.model import Graph
from hoglint.plugins import (
    REGISTRY,
    MemoryPackStore,
    Pack,
    PackReader,
    PackServices,
    PackSink,
    PackStore,
    ProducerFailure,
)

if TYPE_CHECKING:
    from hoglint.core.config import CoreConfig
    from hoglint.native.changes import Capture


def active_packs(config: Config) -> list[tuple[Pack, Mapping[str, Any]]]:
    out = []
    for name in config.pack_sections:
        section = config.sections.get(name)
        pack = REGISTRY.packs.get(name)
        if pack is not None and isinstance(section, dict):
            out.append((pack, section))
    return out


@dataclass(frozen=True, slots=True)
class PolicyFile:
    """A policy file a pack's section names: its bytes, or the error that reading them raised,
    raised again where the pack would have read the file."""

    value: str
    data: bytes = b""
    error: Exception | None = None


def policy_file_keys(pack: Pack, section: Mapping[str, Any]) -> list[str]:
    """The keys of `section` that name one of the pack's policy files, in the pack's order."""
    return [key for key in getattr(pack, "policy_file_keys", ()) if isinstance(section.get(key), str) and section[key]]


def read_policy_files(pack: Pack, section: Mapping[str, Any], listing: Listing) -> dict[str, PolicyFile]:
    """The bytes of each policy file the pack's section names, read once before any pack runs. A
    path under the code root is read from the run's snapshot (`listing`), as every other input of
    the run is; an absolute path, which `PolicyFiles.anchored` makes for a policy root of its own,
    is read as it is. A file the snapshot does not hold or cannot read is an error the pack fails on."""
    keys = policy_file_keys(pack, section)
    relative = [snapshot_path(section[key]) for key in keys if not Path(section[key]).is_absolute()]
    try:
        known = listing.read(relative)
    except Exception as error:  # noqa: BLE001 - the pack fails on it, as on any unreadable policy file
        return {key: PolicyFile(section[key], error=error) for key in keys}
    out = {}
    for key in keys:
        value = section[key]
        try:
            out[key] = PolicyFile(value, read_policy_file(value, listing, known))
        except OSError as error:
            out[key] = PolicyFile(value, error=error)
    return out


def read_policy_file(value: str, listing: Listing, known: Mapping[str, bytes]) -> bytes:
    if Path(value).is_absolute():
        return Path(value).read_bytes()
    path = snapshot_path(value)
    data = known.get(path) if path in listing.modes else None
    on_disk = listing.disk_file(path) if path in listing.modes and data is None else None
    if on_disk is not None:
        try:
            data = (listing.repo / on_disk).read_bytes()
        except OSError:
            data = None
    if data is None:
        raise FileNotFoundError(f"{value}: the snapshot holds no file there that hoglint can read")
    return data


def read_pack_policies(packs: list[tuple[Pack, Mapping[str, Any]]], listing: Listing) -> PackPolicies:
    return {pack.name: read_policy_files(pack, section, listing) for pack, section in packs}


# Each active pack's policy files by key, by pack name.
PackPolicies = Mapping[str, Mapping[str, PolicyFile]]


class PackFiles:
    """One pack's policy files as it reads them: exactly the files its `policy_file_keys` name,
    from the bytes read before the packs ran (`PolicyFile`), each under a path of its own that
    the section names instead. A pack that asks for any other file finds nothing."""

    def __init__(self, section: Mapping[str, Any], files: Mapping[str, PolicyFile]) -> None:
        self.section = section
        self.files = files

    def section_and_bytes(self) -> tuple[dict[str, Any], dict[str, bytes]]:
        """The section with each policy file key naming the file's own path, and the bytes by
        that path. A file that could not be read raises its stored error."""
        out = dict(self.section)
        data: dict[str, bytes] = {}
        for key, file in self.files.items():
            if file.error is not None:
                raise file.error
            inside = Path(file.value).name if Path(file.value).is_absolute() else snapshot_path(file.value)
            path = (Path(key) / inside).as_posix()
            data[path] = file.data
            out[key] = path
        return out, data


class DirectoryPackStore:
    """The packs' store (`PackStore`) as files of one directory under the cache root. A missing
    file is a miss; an OSError fails the run's packs store once (`RunStores.fail`)."""

    def __init__(self, root: Path, stores: RunStores) -> None:
        self.root = root
        self.stores = stores

    def read(self, name: str) -> bytes | None:
        try:
            return (self.root / name).read_bytes()
        except FileNotFoundError:
            return None

    def write(self, name: str, data: bytes) -> None:
        write_atomic(self.root / name, data)

    def fail(self, what: str, error: OSError) -> None:
        self.stores.fail(PACKS_STORE.name, error, what)


def run_packs(
    packs: list[tuple[Pack, Mapping[str, Any]]],
    reader: PackReader,
    sink: PackSink,
    policies: PackPolicies,
    store: PackStore | None = None,
) -> None:
    """Each active pack in order, into one sink, each with its own policy files as `policies`
    has them (`PackFiles`) and the shell's pack store. A pack that raises, or whose policy file
    is missing, is a failed producer."""
    store = store if store is not None else MemoryPackStore()
    for pack, section in packs:
        try:
            own, files = PackFiles(section, policies[pack.name]).section_and_bytes()
            pack.produce(own, reader, sink, PackServices(files, store))
        except Exception as error:  # noqa: BLE001 - a failed pack makes its rules incomplete, never clean
            reason = f"{type(error).__name__}: {error}"
            sink.fail(pack.name, ProducerFailure(reason, frozenset(pack.edge_kinds | pack.refined_kinds)))


class GraphSource:
    """Builds and caches one Graph per (code root, staged or git tree, config sections). A subclass
    builds it (`hoglint.native.source.NativeGraphSource`).

    `tree` names a git tree whose blobs are the code, read by id with no checkout. `stores` are
    the run's stores (the environment's by default). `facts` is the fact source the core reads
    through: by default one that repairs a cache miss from git or disk (`FactSource`)."""

    def __init__(
        self,
        work_dir: Path,
        stores: RunStores | None = None,
        listings: Listings | None = None,
        facts: FactSource | None = None,
    ) -> None:
        self.work_dir = work_dir
        self.stores = stores or RunStores.of_environment()
        self.listings = listings or Listings()
        self.facts = facts or FactSource.repairing()
        self.cache: dict[tuple[str, str], Graph] = {}
        # The same graphs by what their core reads (`core_key`): `build_core` reuses one, as the
        # packs a full build runs add edges and symbol facts but no core symbol or module.
        self.cores: dict[tuple[str, CoreConfig, FactNeeds], Graph] = {}

    def listing_of(self, code_root: Path, tree: str = "") -> Listing:
        """The snapshot a build reads: the git tree, or the working tree as git sees it (D40)."""
        return self.listings.of(code_root, tree)

    @staticmethod
    def key(code_root: Path, config: Config, staged: bool, tree: str = "") -> tuple[str, str]:
        """The snapshot, and the config inputs outside it (`ConfigInputs`): the contract and export
        surfaces come from [exports] and [shapes] and change what core produces."""
        snapshot = f":tree={tree}" if tree else ":staged" if staged else ""
        return f"{code_root}{snapshot}", ConfigInputs.of(config).key()

    def build(
        self,
        code_root: Path,
        config: Config,
        staged: bool = False,
        tree: str = "",
        policies: PackPolicies | None = None,
        capture: Capture | None = None,
    ) -> Graph:
        """`policies` are the packs' policy files as the run read them (`RunInputs`); without
        them they are read here from the snapshot. A `capture` records the link into the change
        store (`NativeAnalysis`), so a build with one is never served from this source's cache."""
        key = self.key(code_root, config, staged, tree)
        if capture is not None or key not in self.cache:
            if policies is None:
                policies = read_pack_policies(active_packs(config), self.listing_of(code_root, tree))
            self.cache[key] = self.build_fresh(code_root, config, policies, staged, tree, capture)
            self.cores[self.core_key(code_root, config, staged, tree)] = self.cache[key]
        return self.cache[key]

    def holds(self, code_root: Path, config: Config, staged: bool = False, tree: str = "") -> bool:
        """Whether `build` serves this snapshot and config from the cache, with no capture."""
        return self.key(code_root, config, staged, tree) in self.cache

    def release(self) -> None:
        """Lets go of every graph this source built, so the source keeps none of them alive."""
        self.cache.clear()
        self.cores.clear()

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

    def build_fresh(
        self,
        code_root: Path,
        config: Config,
        policies: PackPolicies,
        staged: bool,
        tree: str = "",
        capture: Capture | None = None,
    ) -> Graph:
        """The graph of one snapshot: `NativeGraphSource` links it in Rust."""
        raise NotImplementedError

    def build_core(self, code_root: Path, config: Config, tree: str = "") -> Graph:
        """The graph of one snapshot with core's edges only: no pack runs. `NativeGraphSource`
        links it in Rust."""
        raise NotImplementedError
