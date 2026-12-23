"""Ledger lines that a commit makes stale in files it does not stage (LOCALITY row 22, the part
outside the commit's files; docs/research/focused-design.md sections 5.1 and 5.4).

A focused check judges the commit's files and counts every other file from the index. Two
relations reach past that, and the index keeps what each one needs per file and blob:

- Offers. An `offered` rule keeps or drops a row by whether an export hands the row's origin to
  the row's source, so an export module that starts or stops handing out an origin changes rows
  in every file that names that origin. `OfferReaders` compares the hand-outs of the commit's
  modules with HEAD's, finds the files whose ledger lines name a changed origin, and the check
  judges their edges too.
- The group graph of a cycle rule. Every pair of groups inside one strongly connected part is a
  finding, so a commit that drops edges can break a cycle whose other edges sit in other files.
  `PackageCycles` keeps each file's edges per pair and finds the cycles again with the commit's
  edges in place of HEAD's.

Where the index cannot settle a line exactly, `hand_off` says why, and the full check decides.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from hoglint.config.model import Config, RuleSpec
from hoglint.focused.evaluate import at_head
from hoglint.focused.index import FileResults, FocusedIndex, IndexKey, line_key
from hoglint.ledger.file import LineKey
from hoglint.ledger.growth import DST_SYMBOL
from hoglint.native.rules import NativeRuleContext
from hoglint.rules.graphs import CyclePrimitive, CycleRow, strongly_connected

# The lookup that says the index holds these relations, with the cycle rules its pairs are of.
RELATIONS = "relations"
# At most this many files a check judges for a changed offer; past it the full check decides.
READER_CAP = 200

# (cycle rule, source group, destination group)
type Pair = tuple[str, str, str]


def offer_rules(config: Config) -> tuple[dict[str, int], list[str]]:
    """Per ledger rule an offer decides (`offered`), the place of `dst.symbol` in its identity;
    and the ones whose identity has no `dst.symbol`, whose lines name no origin."""
    placed: dict[str, int] = {}
    unplaced: list[str] = []
    for spec in config.rules.values():
        if spec.offered is None or not spec.ledger:
            continue
        if DST_SYMBOL in spec.identity:
            placed[spec.id] = spec.identity.index(DST_SYMBOL)
        else:
            unplaced.append(spec.id)
    return placed, sorted(unplaced)


def cycle_rules(config: Config) -> list[RuleSpec]:
    """The ledger cycle rules whose identity is the pair of groups, so a pair names its line."""
    out: list[RuleSpec] = []
    for spec in config.rules.values():
        if spec.primitive != "cycle" or not spec.ledger:
            continue
        group = CyclePrimitive.group_of(config, spec)
        if spec.identity == (f"src.{group}", f"dst.{group}"):
            out.append(spec)
    return sorted(out, key=lambda spec: spec.id)


def records_of(link: Any, modules: list[str] | None) -> dict[str, list[list[str]]]:
    """Each module of `modules` (every one: None) that hands out something, with its hand-outs as
    the index keeps them."""
    return {module: [list(pair) for pair in records] for module, records in link.hand_out_records(modules) if records}


def cycle_rows(ctx: NativeRuleContext, specs: Iterable[RuleSpec]) -> dict[str, list[CycleRow]]:
    """The rows each cycle rule's evaluator gives: of every edge in a whole run, of the judged
    sources' edges in a focused one."""
    return {spec.id: ctx.cycle_rows(CyclePrimitive(ctx, spec)) for spec in specs}


def edge_pairs(
    rows: Mapping[str, list[CycleRow]], modules: Mapping[str, str], core_count: int
) -> dict[str, dict[Pair, list[int]]]:
    """Per file, the edges of each group pair, `[core, pack]`. A row belongs to its source
    module's file; pack edges come after the core ones."""
    out: dict[str, dict[Pair, list[int]]] = {}
    for rule, found in rows.items():
        for row in found:
            if row.pair is None:
                continue
            path = modules.get(row.src)
            if path is None:
                continue
            counts = out.setdefault(path, {}).setdefault((rule, row.pair[0], row.pair[1]), [0, 0])
            counts[0 if row.edge < core_count else 1] += 1
    return out


def pair_rows(pairs: Mapping[Pair, list[int]]) -> list[list[Any]]:
    return [[rule, src, dst, core, pack] for (rule, src, dst), (core, pack) in sorted(pairs.items())]


def pairs_of(found: FileResults | None) -> dict[Pair, list[int]]:
    if found is None:
        return {}
    return {(rule, src, dst): [core, pack] for rule, src, dst, core, pack in found.pairs}


def full_run_relations(run: Any, results: dict[str, FileResults], blobs: Mapping[str, str]) -> dict[str, Any] | None:
    """Adds the relations of a first run to its per-file results: every export module's hand-outs
    and every file's group pairs, from the full run's link and rule context. Gives the lookup
    that says the index holds them, or None when the run has no native rule context."""
    ctx = run.result.labeler.context
    if not isinstance(ctx, NativeRuleContext):
        return None
    link = run.graph.link
    modules = run.graph.modules

    def at(path: str) -> FileResults:
        if path not in results:
            results[path] = FileResults(blobs[path])
        return results[path]

    for module, records in records_of(link, None).items():
        path = modules.get(module)
        if path in blobs:
            at(path).handouts = records
    specs = cycle_rules(run.result.config)
    for path, pairs in edge_pairs(cycle_rows(ctx, specs), modules, link.core_count()).items():
        if path in blobs:
            at(path).pairs = pair_rows(pairs)
    return {"cycles": [spec.id for spec in specs]}


def head_results(
    results: Mapping[str, list[FileResults]], heads: Mapping[str, str], index_blobs: Mapping[str, str]
) -> tuple[dict[str, FileResults], set[str]]:
    """Each commit file's results at HEAD's blob, from the index. For a file whose HEAD blob the
    index never judged (head-stale), its newest results stand in and its path is in the second
    set. A file HEAD lacks has none."""
    out: dict[str, FileResults] = {}
    guessed: set[str] = set()
    for path, versions in results.items():
        if path not in heads:
            out[path] = FileResults("")
            continue
        found = at_head(path, versions, heads, index_blobs)
        if found is None:
            guessed.add(path)
            found = versions[0] if versions else FileResults("")
        out[path] = found
    return out, guessed


class OfferReaders:
    """The files beside the commit's whose ledger lines a changed offer decides. `head` holds
    HEAD's hand-outs of each commit module, `guessed` the modules whose HEAD blob the index never
    judged. `find` runs once the commit's modules are linked: it compares their hand-outs with
    HEAD's, reads the lines of the `offered` rules that name a changed origin, and keeps the files
    that hold them as `readers`. Their rows at HEAD are the index's, so a stale one, or more than
    `READER_CAP`, leaves the verdict to the full check (`hand_off`)."""

    def __init__(
        self,
        index: FocusedIndex,
        key: IndexKey,
        config: Config,
        head: dict[str, set[tuple[str, str]]],
        guessed: frozenset[str],
        commit: frozenset[str],
        stale: frozenset[str],
    ) -> None:
        self.index = index
        self.key = key
        self.rules, self.unplaced = offer_rules(config)
        self.head = head
        self.guessed = guessed
        self.commit = commit
        self.stale = stale
        self.done = False
        self.changed: set[tuple[str, str]] = set()
        self.readers: set[str] = set()
        self.hand_off = ""

    @staticmethod
    def of(
        index: FocusedIndex,
        key: IndexKey,
        config: Config,
        heads: Mapping[str, FileResults],
        guessed: set[str],
        modules: Mapping[str, str],
        commit: frozenset[str],
        stale: frozenset[str],
    ) -> OfferReaders:
        """From the commit files' results at HEAD (`head_results`) and their modules (module ->
        path)."""
        head = {module: {(m, n) for m, n in heads[path].handouts} for module, path in modules.items()}
        guessed_modules = frozenset(module for module, path in modules.items() if path in guessed)
        return OfferReaders(index, key, config, head, guessed_modules, commit, stale)

    def find(self, link: Any) -> set[str]:
        """The readers of the origins whose offers the commit changed; their views must be
        installed before the check judges them. Runs once."""
        if self.done:
            return self.readers
        self.done = True
        fresh = {
            module: {(m, n) for m, n in records} for module, records in records_of(link, sorted(self.head)).items()
        }
        for module, before in sorted(self.head.items()):
            after = fresh.get(module, set())
            if before == after:
                continue
            if module in self.guessed:
                self.hand_off = "a changed export module whose HEAD blob the index never judged"
                return set()
            self.changed |= before ^ after
        if not self.changed:
            return set()
        if self.unplaced:
            self.hand_off = "a changed offer and an offered rule with no dst.symbol"
            return set()
        # An edge to a whole module is offered what an export offers of the module's names.
        names = {name for _, name in self.changed} | {module for module, _ in self.changed}
        readers: set[str] = set()
        for rule, at in sorted(self.rules.items()):
            for text, paths in self.index.rule_counts(self.key, rule).items():
                identity = line_key(text)[1]
                if at < len(identity) and identity[at] in names:
                    readers.update(paths)
        readers -= self.commit
        if readers & self.stale:
            self.hand_off = "a stale file whose ledger line a changed offer decides"
            return set()
        if len(readers) > READER_CAP:
            self.hand_off = f"more than {READER_CAP} files whose ledger lines a changed offer decides"
            return set()
        self.readers = readers
        return readers


def cyclic(graph: Mapping[Pair, int], rule: str) -> tuple[set[tuple[str, str]], dict[str, int]]:
    """The pairs of `rule` inside one strongly connected part of `graph`, and each group's part."""
    pairs = sorted((src, dst) for (name, src, dst), n in graph.items() if name == rule and n > 0)
    parts = strongly_connected(pairs)
    inside = {(src, dst) for src, dst in pairs if parts.get(src) is not None and parts.get(src) == parts.get(dst)}
    return inside, parts


class PackageCycles:
    """The stale lines of cycle rules that a commit causes (row 22 through row 15). `head` holds
    each commit file's pairs at HEAD's blob (`guessed`: the files whose HEAD blob the index never
    judged), `judged` every present file the check judges: the commit's, the refreshed ones and
    the offer readers, `stale` every stale file.

    `judge` counts the judged files' edges per pair from the evaluator. When the commit's files
    have fewer edges of a pair than at HEAD, it builds the group graph at HEAD and staged, from
    the index's pairs of every other file and the commit's at HEAD and now, and each pair inside
    a cycle at HEAD and not staged is a line the check judges (`served`, staged count 0), with
    HEAD's count 1 (`head_counts`). A focused link holds no pack edge, so the staged side keeps
    the commit files' pack edges of HEAD. What the index cannot know goes to the full check
    (`hand_off`): a commit file whose HEAD blob it never judged, a renamed file, a commit file
    with pack edges at HEAD or one where `pack_sited` says a pack may site one, and a cycle that
    splits while a stale file holds an edge inside it.
    A pair left with no edge is served beside stale files too: only an edge that a stale file
    gained since the index read it could keep the pair, and the index cannot know one.

    `recorded` holds the ledger's lines of these rules when the index is not HEAD's for a commit
    file, else nothing: HEAD's graph is then unknown, and `broken` keeps the recorded pairs that no
    cycle of the staged graph holds and the check does not serve (`FocusedCheck.stale_outside`)."""

    def __init__(
        self,
        index: FocusedIndex,
        key: IndexKey,
        specs: list[RuleSpec],
        head: dict[str, dict[Pair, list[int]]],
        guessed: frozenset[str],
        commit: frozenset[str],
        judged: frozenset[str],
        stale: frozenset[str],
        renamed: bool,
        pack_sited: Callable[[], bool],
        recorded: frozenset[LineKey],
    ) -> None:
        self.index = index
        self.key = key
        self.specs = specs
        self.head = head
        self.guessed = guessed
        self.commit = commit
        self.judged = judged
        self.stale = stale
        self.renamed = renamed
        self.pack_sited = pack_sited
        self.recorded = recorded
        # Per judged file, its core edges per pair, which the patch writes.
        self.fresh: dict[str, dict[Pair, int]] = {}
        self.lost: set[Pair] = set()
        self.served: dict[LineKey, int] = {}
        self.head_counts: dict[LineKey, int] = {}
        self.broken: set[LineKey] = set()
        self.hand_off = ""

    def commit_pairs(self) -> tuple[Counter[Pair], Counter[Pair]]:
        """The commit files' edges per pair at HEAD and staged."""
        before: Counter[Pair] = Counter()
        after: Counter[Pair] = Counter()
        for path in sorted(self.commit):
            for pair, (core, pack) in self.head.get(path, {}).items():
                before[pair] += core + pack
                if path in self.judged:
                    after[pair] += pack
            for pair, core in self.fresh.get(path, {}).items():
                after[pair] += core
        return before, after

    def graphs(
        self, stored: Mapping[str, Mapping[Pair, list[int]]], before: Counter[Pair], after: Counter[Pair]
    ) -> tuple[Counter[Pair], Counter[Pair]]:
        """The group graph at HEAD and staged. A judged file outside the commit has one blob at
        HEAD and staged: a refreshed one counts its fresh edges in both, an offer reader the
        index's at HEAD and its fresh ones staged."""
        was: Counter[Pair] = Counter(before)
        now: Counter[Pair] = Counter(after)
        for path, pairs in stored.items():
            if path in self.commit:
                continue
            for pair, (core, pack) in pairs.items():
                if path not in self.judged:
                    was[pair] += core + pack
                    now[pair] += core + pack
                    continue
                was[pair] += pack if path in self.stale else core + pack
                now[pair] += pack
        for path, pairs in self.fresh.items():
            if path in self.commit:
                continue
            for pair, core in pairs.items():
                now[pair] += core
                if path in self.stale:
                    was[pair] += core
        return was, now

    def stale_inside(
        self, stored: Mapping[str, Mapping[Pair, list[int]]], rule: str, parts: dict[str, int], part: int
    ) -> bool:
        """Whether a stale file the check did not judge holds an edge between two groups of one
        part of HEAD's graph: the index read it at another blob."""
        for path in self.stale - self.judged:
            for name, src, dst in stored.get(path, {}):
                if name == rule and parts.get(src) == part and parts.get(dst) == part:
                    return True
        return False

    def unsettled(self) -> str:
        """Why the stale lines found need the full check, or "" when the index settles them."""
        if self.guessed & self.commit:
            return "a commit file whose HEAD blob the index never judged, beside a broken cycle"
        if self.renamed:
            return "a renamed file beside a broken cycle"
        if any(pack for pairs in self.head.values() for _, pack in pairs.values()) or self.pack_sited():
            return "a commit file where a pack may add an edge, beside a broken cycle"
        return ""

    def judge(self, ctx: NativeRuleContext) -> None:
        graph: Any = ctx.graph
        counted = edge_pairs(cycle_rows(ctx, self.specs), graph.modules, graph.link.core_count())
        self.fresh = {
            path: {pair: core for pair, (core, _) in pairs.items()}
            for path, pairs in counted.items()
            if path in self.judged
        }
        before, after = self.commit_pairs()
        self.lost = {pair for pair, n in before.items() if after[pair] < n}
        if not self.lost and not self.recorded:
            return
        stored: dict[str, dict[Pair, list[int]]] = {}
        for rule, path, src, dst, core, pack in self.index.pairs(self.key):
            stored.setdefault(path, {})[(rule, src, dst)] = [core, pack]
        was, now = self.graphs(stored, before, after)
        for spec in self.specs:
            inside_was, parts = cyclic(was, spec.id)
            inside_now, _ = cyclic(now, spec.id)
            for src, dst in sorted(inside_was - inside_now):
                if now[(spec.id, src, dst)] > 0 and self.stale_inside(stored, spec.id, parts, parts[src]):
                    self.hand_off = "a cycle that splits while a stale file holds an edge inside it"
                    return
                self.served[(spec.id, (src, dst))] = 0
                self.head_counts[(spec.id, (src, dst))] = 1
            self.broken |= {line for line in self.recorded if line[0] == spec.id and line[1] not in inside_now}
        self.broken -= self.served.keys()
        if self.served:
            self.hand_off = self.unsettled()


def written_relations(
    written: Mapping[str, FileResults],
    old: Mapping[str, FileResults],
    records: Mapping[str, list[list[str]]],
    module_of: Mapping[str, str],
    cycles: PackageCycles | None,
) -> None:
    """The relations of the files a patch writes: each module's hand-outs from the link, and its
    pairs with the core edges the check counted and the pack edges the index held. With no
    `cycles` the pairs stay the index's."""
    for path, found in written.items():
        found.handouts = records.get(module_of.get(path, ""), [])
        stored = pairs_of(old.get(path))
        if cycles is None:
            found.pairs = pair_rows(stored)
            continue
        pairs: dict[Pair, list[int]] = {pair: [0, pack] for pair, (_, pack) in stored.items() if pack}
        for pair, core in cycles.fresh.get(path, {}).items():
            pairs.setdefault(pair, [0, 0])[0] = core
        found.pairs = pair_rows(pairs)
