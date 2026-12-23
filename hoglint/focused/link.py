"""The focused link: the change core's partial link of the commit's files against the index root,
with no reader propagation, and the on-demand refresh of the stale files they read
(docs/research/focused-design.md section 4, steps 5 and 6). With the index's lazy parts it installs only the
views the focused judgment reads (section "Cut A2", `install_focused`).

`partial` (hoglint/native/changes.py) selects the changed files and every reader whose answer can
change, over up to eight rounds. A focused check judges only the commit's own files, so their
readers are left as the index holds them: they are off the commit's staged lines. What the commit's
files read is refreshed instead, when the index holds an older blob of it.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any

from hoglint.focused.index import Changes, HandOutStore, LazyData, named_paths
from hoglint.focused.symbols import PackSymbols
from hoglint.ledger.cache import change_store
from hoglint.native.answer_store import Miss, Reader, connect, directory_digest
from hoglint.native.changes import Capture, Prediction, WriterInputs, finish_late, link_round, open_candidates

# At most this many stale files a check refreshes; past it, every row that reads another stale
# file only warns.
REFRESH_CAP = 50
# Link rounds: the commit's files, then the stale files the first round read, then once more.
MAX_ROUNDS = 3


class Relist(Exception):
    """The commit's files import stale files that only the staged tree holds (`paths`). The link's
    listing is fixed before its first round, so the check starts again with them in it."""

    def __init__(self, paths: frozenset[str]) -> None:
        super().__init__(f"{len(paths)} stale files the index lacks")
        self.paths = paths


class IndexMoved(Exception):
    """Another check patched the index after this one read it: the change store's root is not the
    one this check's blob map and rows pair with (`FocusedCapture.root`), so the link would reuse
    rows of another tree for files this check holds unchanged."""


@dataclass
class LazyViews:
    """What a focused check needs to install only the views its judgment reads (Cut A2), and
    what it did. `data` None: the index holds no lazy parts that pair with its root, so the check
    installs every view and its patch writes them (`mode` "bootstrap"). `kinds` is the plan's
    `[kinds]` as JSON and `digest` its sha256; `symbol_facts` the index's pack symbol facts."""

    store: HandOutStore
    data: LazyData | None
    kinds: str
    digest: str
    symbol_facts: list[tuple[str, list[tuple[str, str]]]]
    # "lazy", "bootstrap", or "full: <why the page cannot serve>".
    mode: str = ""
    # The modules of the files the check linked (its selection), whose rows and hand-outs change.
    modules: list[str] = field(default_factory=list)
    # The files whose views were installed.
    files: int = 0


@dataclass
class FocusedCapture(Capture):
    """The active target of a focused check. `identity` names the index root in the change store,
    and `root` is the digest of the one the index's other parts pair with (`IndexMeta.root`).
    `staged` holds every source blob of the staged tree, `stale_modules` the module of every stale
    file; the counts that the harness reads are kept here. `payer_files` are stale files to refresh
    in the first round whatever the commit reads: the payers of a block the first pass doubted.
    `loader_files` are the commit and refreshed files whose loader calls a pack turns into edges
    (hoglint/focused/loader_calls.py): they send the commit to a first run, or to the full check
    when the index holds each of them at its staged blob. `symbols` are the index's pack symbol
    facts, and `symbols_moved` says why the commit's files may move one a served rule reads
    (hoglint/focused/symbols.py): that sends the commit to a first run; else `symbol_lookups` are
    the symbol lookups its patch writes, None to keep the stored ones.
    `offers` finds the files whose ledger lines a changed offer of the commit decides
    (hoglint/focused/relations.py `OfferReaders`): the check installs their views and judges
    their edges, and does not link them again. `linked` are stale files only the staged tree
    holds that the rolled listing has at their staged blobs (`Relist`); they count as refreshed."""

    identity: str = ""
    root: bytes = b""
    changes: Changes | None = None
    staged: dict[str, str] = field(default_factory=dict)
    stale_modules: dict[str, str] = field(default_factory=dict)
    payer_files: frozenset[str] = frozenset()
    linked: frozenset[str] = frozenset()
    refresh_cap: int = REFRESH_CAP
    refreshed: set[str] = field(default_factory=set)
    stale_reads: set[str] = field(default_factory=set)
    capped: bool = False
    rounds: int = 0
    lazy: LazyViews | None = None
    candidates_open: bool = False
    loader_files: list[str] = field(default_factory=list)
    symbols: PackSymbols | None = None
    symbols_moved: str = ""
    symbol_lookups: dict[str, Any] | None = None

    offers: Any = None

    # A link from the index that fails hands the check to a first run, never to a cold link.
    cold_fallback = False

    def link_stored(
        self, native: Any, arguments: tuple[Any, ...], recover: bool, analyzed: list[str], partial_on: bool
    ) -> tuple[Any, tuple[int, int]]:
        """The commit's files against the index (`focused_link`)."""
        return focused_link(self, native, arguments, recover, analyzed)

    def offer_readers(self, link: Any) -> set[str]:
        return set() if self.offers is None else self.offers.find(link)

    def stale_read(self, names: Iterable[str]) -> set[str]:
        """The stale files that `names` (module or dotted names) read, by the longest module."""
        return named_paths(names, self.stale_modules)

    def adds_named(self, imports: Iterable[str], words: set[str]) -> set[str]:
        """The stale files only the staged tree holds that `imports` (absolute import targets)
        name and that are not linked yet: the module, its packages, and the submodule
        `package.name` of a `from package import name` (`words` holds the imported names)."""
        assert self.changes is not None
        added = {module: path for module, path in self.stale_modules.items() if path in self.changes.added_stale}
        if not added:
            return set()
        children: dict[str, dict[str, str]] = {}
        for module, path in added.items():
            package, _, name = module.rpartition(".")
            children.setdefault(package, {})[name] = path
        named: set[str] = set()
        for target in imports:
            head = target
            while head:
                if head in added:
                    named.add(added[head])
                head = head.rpartition(".")[0]
            for name, path in children.get(target, {}).items():
                if name in words:
                    named.add(path)
        return named - self.refreshed

    def next_refresh(self, paths: Iterable[str], selected: set[str]) -> set[str]:
        """Of the stale files in `paths`, the ones to link at their staged blob now, in path order
        within the cap. A stale file the index or the staged tree lacks is never refreshed: it
        would change the listing the link was built on. Those, and the ones past the cap, are
        stale reads: a row that names one only warns."""
        assert self.changes is not None
        read = {path for path in paths if path in self.changes.stale} - selected - self.refreshed
        self.stale_reads.update(read - self.changes.modified_stale)
        wanted = sorted(read & self.changes.modified_stale)
        room = max(0, self.refresh_cap - len(self.refreshed))
        if len(wanted) > room:
            self.capped = True
            self.stale_reads.update(wanted[room:])
            wanted = wanted[:room]
        return set(wanted)

    def relink(self, paths: set[str], arguments: tuple[Any, ...]) -> tuple[Any, ...]:
        """The link arguments with `paths` at their staged blobs; the live inputs follow."""
        assert self.inputs is not None
        new = {path: self.staged[path] for path in paths}
        blobs = [(path, new.get(path, oid), disk) for path, oid, disk in arguments[1]]
        self.inputs = dataclasses.replace(self.inputs, blobs={**self.inputs.blobs, **new})
        self.refreshed.update(paths)
        return (arguments[0], blobs, *arguments[2:])


class FocusPrediction(Prediction):
    """The change core's prediction, with no reader: `choose` selects the named files and the
    other files of their modules, and `membership` checks a listing change without waking its
    readers."""

    WAKES_READERS = False

    def choose(self, paths: Iterable[str]) -> None:
        old, new = self.blob_changes(paths)
        chosen = sorted(old.keys() | new.keys())
        self.work["changed_sources"] = self.work.get("changed_sources", 0) + len(chosen)
        if not chosen:
            return
        names = dict(zip(chosen, self.native.module_names(self.snap.roots, chosen), strict=True))
        self.names.update(names)
        self.before.update({path: {} for path in old})
        self.listing.update(old.keys() ^ new.keys())
        for path, module in names.items():
            self.select(path, module)

    def import_names(self, paths: Iterable[str]) -> set[str]:
        """The absolute imports of `paths` at their current blobs, from the interface memo where it
        holds them (`Prediction.interfaces` collects the new side's in `self.imports`). Relative
        imports are not listed there; the first link round's fetched files cover them."""
        current = {path: self.snap.blobs[path] for path in paths if path in self.snap.blobs}
        if not current:
            return set()
        self.interfaces({}, current)
        return set(self.imports)


def install_focused(
    active: FocusedCapture, lazy: LazyViews, native: Any, link: Any, reader: Reader, selection: set[str]
) -> None:
    """Installs only the views the focused judgment reads (docs/research/focused-design.md "Cut A2"). Pass A
    installs the modules of the commit's and the selection's files; the focus over their edges,
    with the index's hand-outs of every other module (`HandOutStore`), names what pass B installs.
    Pass B opens the symbol page over the selection's rows. A page that cannot serve exactly takes
    pass C: every view, as a check with no lazy parts. The candidates are open at the end."""
    assert active.inputs is not None
    assert active.changes is not None
    assert active.work is not None
    assert lazy.data is not None
    work = active.work
    roots = active.inputs.roots
    commit = sorted(active.changes.commit | active.refreshed)
    seeds = set(selection) | set(commit)
    # Every module of a commit file, refreshed or not, and of each file the link made again: a
    # superset of the modules judged, so the views installed cover the judged edges' focus, and
    # the modules the selection's inherit edges name, whose symbols the symbol page reads.
    sources = sorted({module for module in native.module_names(roots, sorted(seeds)) if module})
    lazy.modules = sorted({module for module in native.module_names(roots, sorted(selection)) if module})
    link.install_views(reader, selection, seeds)
    open_candidates(active, reader, link, work)
    # From here a failure closes the candidates the check opened (`NativeAnalysis.run`).
    active.candidate_link = link
    link.build_unfrozen_index()
    # The commit's hand-outs are known now. The offer readers' edges must be in the link before
    # the focus reads them.
    readers = active.offer_readers(link)
    if readers:
        seeds |= readers
        sources = sorted({module for module in native.module_names(roots, sorted(seeds)) if module})
        link.install_views(reader, selection, seeds)
        open_candidates(active, reader, link, work)
        link.build_unfrozen_index()
    _, files = link.focus_files(sources, lazy.store)
    work["lazy_store_reads"] = lazy.store.asked
    wanted = seeds | set(files)
    work["view_pages"], work["view_bytes"] = link.install_views(reader, selection, wanted)
    open_candidates(active, reader, link, work)
    active.candidates_open = True
    # The page reads the pack symbol facts, which a view install drops; `FocusedCheck.build`
    # adds them again, to the same values.
    link.add_symbol_facts(lazy.symbol_facts)
    link.build_unfrozen_index()
    data = lazy.data
    why = link.focus_symbols(data.page, data.owners, data.links, lazy.modules, lazy.kinds)
    if why is None:
        lazy.mode = "lazy"
        lazy.files = len(wanted)
        work["query_bytes"] = link.patch_queries(reader, selection, True)
        return
    lazy.mode = f"full: {why}"
    work["view_pages"], work["view_bytes"] = link.install_views(reader, selection)
    open_candidates(active, reader, link, work)
    work["query_bytes"] = link.patch_queries(reader, selection)


def stale_adds(active: FocusedCapture, prediction: FocusPrediction) -> set[str]:
    """The stale files only the staged tree holds that the commit's files import, and those that
    these import in turn, in path order within the refresh cap. `prediction.import_names` must
    have read the commit's files. The rolled tree lacks these files, so an import of one would not
    resolve in the link, where it resolves in the full hook. Relative imports are not read: a row
    that names such a file only warns (`FocusedLineReport.findings`). Past the cap, the rest are
    stale reads."""
    found: set[str] = set()
    while True:
        named = sorted(active.adds_named(prediction.imports, prediction.scan_names) - found)
        room = max(0, active.refresh_cap - len(active.refreshed) - len(found))
        if len(named) > room:
            active.capped = True
            active.stale_reads.update(named[room:])
            named = named[:room]
        if not named:
            return found
        found.update(named)
        # Their imports join the prediction's, so the next pass finds the files they name.
        prediction.interfaces({}, {path: active.staged[path] for path in named})


def focused_link(
    active: FocusedCapture, native: Any, arguments: tuple[Any, ...], recover: bool, analyzed: list[str]
) -> tuple[Any, tuple[int, int]]:
    """The link of the commit's files and the stale files they read, against the index root. A
    `Miss` or `Damage` here means the index cannot serve: the caller runs a first run. An
    `IndexMoved` sends the commit to the full check."""
    work = active.work
    if active.inputs is None or work is None or active.changes is None:
        raise Miss("missing focused inputs")
    with connect(change_store()) as db:
        db.execute("BEGIN")
        reader = Reader(db, active.identity)
        if directory_digest(reader) != active.root.hex():
            raise IndexMoved
        prediction = FocusPrediction(reader, native, active.inputs, native.Sections({}))
        prediction.namespace = sha256(active.identity.encode()).digest()
        prediction.defer_listing = True
        prediction.choose(active.changes.dirty | active.linked)
        names = prediction.import_names(active.changes.dirty)
        adds = stale_adds(active, prediction)
        # Only the first pass starts again: a second one reads the same imports, and a check
        # that restarted forever would never give a verdict.
        if adds and not active.linked:
            raise Relist(frozenset(adds))
        active.stale_reads.update(adds)
        # The commit's absolute imports name stale files before any link round: refresh them
        # in the first round.
        read = active.stale_read(names)
        first = active.next_refresh(read | active.payer_files, set())
        if first:
            arguments = active.relink(first, arguments)
            prediction.snap = active.inputs
            prediction.choose(first)
        relisted = bool(prediction.listing)
        used = reader.get("used")
        layout = None if relisted else reader.get("layout")
        inputs = WriterInputs(reader, work)
        prefetch = set(prediction.names)
        selection: set[str] = set()
        link: Any = None
        while True:
            active.rounds += 1
            selection = prediction.dirty.copy()
            seeds = {path: body for path in selection if (body := reader.get("answer/" + path)) is not None}
            inputs.fetch(native.Sections.prior_questions(seeds))
            link, _, _ = link_round(
                native, arguments, recover, inputs, used, seeds, prefetch, None, layout, selection, work
            )
            wanted = active.next_refresh(link.fetched(), selection)
            if not wanted or active.rounds >= MAX_ROUNDS:
                break
            arguments = active.relink(wanted, arguments)
            prediction.snap = active.inputs
            prediction.choose(wanted)
            if prediction.dirty == selection:
                break
        snap = active.inputs
        prediction.parts = link.change_parts(snap.roots, snap.blobs if prediction.listing else {}, selection)
        if prediction.listing:
            active.listing_delta = prediction.listing_delta()
            prediction.membership(prediction.listing, prediction.names, prediction.before)
        finish_late(link, prediction, reader, work, True)
        headers = reader.get("headers")
        if headers is None:
            raise Miss("missing file metadata")
        result = (link, link.install_inputs(headers))
        lazy = active.lazy
        if lazy is not None and lazy.data is not None:
            install_focused(active, lazy, native, link, reader, selection)
        else:
            if lazy is not None:
                lazy.mode = "bootstrap"
            work["view_pages"], work["view_bytes"] = link.install_views(reader, selection)
            work["query_bytes"] = link.patch_queries(reader, selection)
        work["view_writes"], work["view_write_bytes"], work["query_writes"], work["query_write_bytes"] = (
            link.changed_views()
        )
        work.update(
            prediction.work,
            base=active.identity,
            dirty=sorted(selection),
            executed=sorted(selection),
            relist=relisted,
            parent_digest=directory_digest(reader),
            rounds=active.rounds,
            reused=len([path for path in analyzed if path not in selection]),
            full_path="focused",
        )
        prediction.remember()
    active.candidate_link = link
    if not active.candidates_open:
        open_candidates(active, reader, link, work)
    return result
