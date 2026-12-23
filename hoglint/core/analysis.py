"""What a run of one snapshot is asked: its options, and what the registered packs need extracted."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from hoglint.core.config import CoreConfig
from hoglint.facts import FactNeeds, default_cache_dir
from hoglint.ledger.cache import RunStores
from hoglint.plugins import REGISTRY

if TYPE_CHECKING:
    from hoglint.ledger.listing import TreeListing
    from hoglint.native.changes import Capture


def registered_needs() -> FactNeeds:
    """What every registered pack asks of the extractor with its defaults."""
    out = FactNeeds()
    for pack in REGISTRY.packs.values():
        fact_needs = getattr(pack, "fact_needs", None)
        if fact_needs is not None:
            out = out | fact_needs({})
    return out


@dataclass(frozen=True)
class FactSource:
    """Where the core reads facts from, handed in by the shell. The core reads a file's facts
    only through it. `recover`: an entry the fact cache cannot give, missing or damaged, is
    extracted again from git or disk before the core gets it, so a cache problem only costs time
    (the production shell). Without it the source serves recorded facts only and a miss fails
    with its path (a harness that runs the core on recorded inputs)."""

    recover: bool = True

    @staticmethod
    def repairing() -> FactSource:
        return FactSource(recover=True)

    @staticmethod
    def recorded() -> FactSource:
        return FactSource(recover=False)


@dataclass(frozen=True)
class AnalysisOptions:
    """`staged` reads the git index instead of the working tree. `cache_dir` None disables the cache.

    `needs` is what the packs that run afterwards ask of the extractor; None means every
    registered pack with its defaults.
    """

    repo: Path
    config: CoreConfig
    work_dir: Path
    staged: bool = False
    cache_dir: Path | None = field(default_factory=default_cache_dir)
    needs: FactNeeds | None = None
    tree: str = ""  # a git tree id: read that tree's blobs instead of the index or the working tree
    listing: TreeListing | None = None  # that tree's listing, when the run has read it
    # The run's stores: its cache switches, and where a store's failure is recorded.
    stores: RunStores = field(default_factory=RunStores.of_environment)
    # The fact source the shell hands in (`FactSource`).
    facts: FactSource = field(default_factory=FactSource.repairing)
    # Set by the callers that record the link into the change store: a quick check's first run,
    # and the quick check itself (hoglint/focused/check.py); and by a full check that links from
    # a stored root (`Commands.root_reader`). None links cold, without recording.
    capture: Capture | None = None
