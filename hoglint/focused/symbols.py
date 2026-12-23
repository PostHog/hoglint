"""The pack symbol facts a quick check reads, and when a commit may move one.

A quick check runs no pack, so its link gets the symbol facts the first run wrote (`SYMBOL_FACTS`).
A check reads them when a served rule reads an entity's kind, a symbol's `decl`, or a field that
falls back to a fact, or when the config declares two kinds (`fact_keys_read`). Only the pack can
tell what its facts read, and a fact can rest on files far from the symbol it sits on: a base
class's file, a module that re-exports a name, a configuration module. So a pack that writes symbol
facts declares its symbol hooks (`hoglint.plugins.Pack`): the first run stores, per file, a digest
of each part of what the facts read in it, and the quick check computes the same digests of the
commit's files on its own link. A file whose digests differ leaves the verdict to a first run,
which rebuilds the index with the pack's own facts. A quick patch takes the patched files' reads
again, so the digests stay true of the rolled tree (`PackSymbols.patched`).
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from hoglint.config.model import Config, KindSpec, RuleSpec
from hoglint.plugins import SymbolView
from hoglint.selectors import Ref, selector_operands
from hoglint.source import active_packs

# The lookups of the first run: each symbol's pack facts, and what the packs' symbol hooks gave,
# by pack name: the context, each file's reads, their union by module, each file's digests.
SYMBOL_FACTS = "symbol_facts"
SYMBOL_CONTEXT = "symbol_context"
SYMBOL_READS = "symbol_reads"
SYMBOL_WANTED = "symbol_wanted"
SYMBOL_INPUTS = "symbol_inputs"
SYMBOL_HOOKS = ("symbol_context", "symbol_reads", "symbol_inputs")
# The packs whose steps wrote symbol facts on the first run, with the keys each wrote.
SYMBOL_WRITERS = "symbol_writers"
# The built-in entity fields a symbol's facts answer: its kinds, and `decl`, its `decl` or `kind`
# fact; and the other facts a kind's tests read.
KIND = "kind"
DECL = "decl"
ABSTRACT = "abstract"
DECORATORS = "decorators"
BASES = "bases"


def entity_fields(spec: RuleSpec) -> set[str]:
    """The entity fields a rule reads, at either end of an edge and where its surface sits
    (`dst.<name>`, not `edge.<name>`): in its selectors, and in its identity columns and growth
    key, where a value that moves takes the rule's ledger key with it."""
    paths = [tuple(column.split(".")) for column in (*spec.identity, *spec.growth_key)]
    paths += [o.path for _, operands in selector_operands(spec) for o in operands if isinstance(o, Ref)]
    return {path[1] for path in paths if len(path) == 2 and path[0] != "edge"}


def kind_keys(kind: KindSpec) -> set[str]:
    """The pack symbol facts that decide which symbols a kind holds (`SymbolFacts::members` in
    src/link/rules/symbols.rs)."""
    out: set[str] = set()
    if kind.decl:
        out.update((KIND, DECL))
    if kind.abstract is False:
        out.add(ABSTRACT)
    if kind.decorated_by:
        out.add(DECORATORS)
    if kind.subclass_of:
        out.add(BASES)
    return out


def fact_keys_read(config: Config, served: Iterable[RuleSpec]) -> frozenset[str]:
    """The pack symbol facts a served rule reads, by key. `kind` reads what decides each kind;
    `decl` reads `decl` and `kind`; a field declared on symbols reads the fact of its name.
    Two kinds are read whatever the rules read: a fact that gives one symbol both is a config
    error, which the full check raises before any rule runs."""
    fields = {name for spec in served for name in entity_fields(spec)}
    out = {name for name in fields if name in config.fields and config.fields[name].on == "symbol"}
    if DECL in fields:
        out.update((KIND, DECL))
    if KIND in fields or len(config.kinds) > 1:
        out.update(key for kind in config.kinds.values() for key in kind_keys(kind))
    return frozenset(out)


def reads_symbol_facts(config: Config, served: Iterable[RuleSpec]) -> bool:
    """Whether a check reads a pack symbol fact (`fact_keys_read`). When it reads none, no quick
    check needs the facts' inputs."""
    return bool(fact_keys_read(config, served))


def symbol_packs(config: Config) -> list[tuple[Any, Mapping[str, Any]]]:
    """The active packs that declare the symbol hooks (`hoglint.plugins.Pack`)."""
    return [(pack, section) for pack, section in active_packs(config) if all(hasattr(pack, h) for h in SYMBOL_HOOKS)]


def wanted_of(reads: Mapping[str, list[list[str]]]) -> dict[str, list[str]]:
    """module -> the tokens any file's reads name in it."""
    out: dict[str, set[str]] = {}
    for found in reads.values():
        for module, token in found:
            out.setdefault(module, set()).add(token)
    return {module: sorted(tokens) for module, tokens in sorted(out.items())}


def symbol_lookups(config: Config, view: SymbolView) -> dict[str, Any]:
    """What a first run stores of the symbol hooks of each pack that has them, by pack name: its
    context, each file's reads, their union by module, and each file's digests."""
    context: dict[str, Any] = {}
    reads: dict[str, Any] = {}
    wanted: dict[str, Any] = {}
    inputs: dict[str, Any] = {}
    for pack, section in symbol_packs(config):
        context[pack.name] = pack.symbol_context(section, view)
        reads[pack.name] = pack.symbol_reads(section, view, None)
        wanted[pack.name] = wanted_of(reads[pack.name])
        inputs[pack.name] = pack.symbol_inputs(section, view, context[pack.name], wanted[pack.name], None)
    return {SYMBOL_CONTEXT: context, SYMBOL_READS: reads, SYMBOL_WANTED: wanted, SYMBOL_INPUTS: inputs}


def moved_part(stored: Mapping[str, str], fresh: Mapping[str, str]) -> str:
    """The first part (`module` first: a file added or deleted moves them all) whose digest
    differs, or "" when none does."""
    for part in sorted(set(stored) | set(fresh), key=lambda name: (name != "module", name)):
        if stored.get(part) != fresh.get(part):
            return part
    return ""


def module_files(view: SymbolView, modules: Iterable[str]) -> list[str]:
    """The repository files of `modules` in the view's link: each one's source and stub."""
    index = view.reader.index
    found = [index.repo_modules.get(module) for module in modules]
    found += [index.stub_of.get(module) for module in modules]
    return sorted({path for path in found if path is not None})


@dataclass(frozen=True)
class StoredSymbols:
    """What the first run stored of the symbol hooks, by pack name (`symbol_lookups`), and the
    fact keys each pack wrote (`SYMBOL_WRITERS`). Each file's reads load only when a patch needs
    them (`reads`)."""

    context: Mapping[str, Any]
    wanted: Mapping[str, dict[str, list[str]]]
    inputs: Mapping[str, dict[str, dict[str, str]]]
    writers: Mapping[str, list[str]]
    reads: Callable[[], Mapping[str, dict[str, list[list[str]]]]]


class PackSymbols:
    """The index's pack symbol facts, decoded once per check (`facts`), and the test that sends a
    commit to a first run when it may move one (`unsettled`). `keys` are the fact keys the served
    rules read (`fact_keys_read`), and `read` is off when there are none; `packs` are the active
    packs with the symbol hooks; `stored` is None for an index without their digests."""

    def __init__(
        self,
        facts: dict[str, dict[str, str]],
        keys: frozenset[str],
        packs: list[tuple[Any, Mapping[str, Any]]],
        stored: StoredSymbols | None,
    ) -> None:
        self.facts = facts
        self.keys = keys
        self.read = bool(keys)
        self.packs = packs
        self.stored = stored

    def uncovered(self) -> str:
        """Why no digest settles the facts the check reads, or "": the index holds none, or a pack
        wrote symbol facts on the first run with no symbol hooks, or wrote a fact the check reads
        that its digest does not cover (`symbol_fields`, hoglint.plugins.Pack). Such a pack's
        facts can move with any file, so every commit after a changed file goes to a first run.
        The index alone tells it, so the check asks before it links."""
        if not self.read:
            return ""
        if self.stored is None:
            return "an index without the inputs of its symbol facts"
        hooked = {pack.name: pack for pack, _ in self.packs}
        for name, written in sorted(self.stored.writers.items()):
            pack = hooked.get(name)
            if pack is None:
                return f"a pack writes symbol facts and declares no symbol hooks ({name})"
            missing = sorted((set(written) & self.keys) - set(getattr(pack, "symbol_fields", ())))
            if missing:
                return (
                    f"a served rule reads a symbol fact the pack's digest does not cover ({name}: {', '.join(missing)})"
                )
        return ""

    def unsettled(self, view: SymbolView, paths: Collection[str]) -> str:
        """Why the files of `paths` (the commit's files whose blob the index lacks, gone ones too,
        and the refreshed ones) may move a fact a served rule reads, or "" when they cannot: the
        digests of what the facts read in them, on the quick link, against the stored ones. Only
        for a check whose facts the digests cover (`uncovered`)."""
        if not self.read or not paths:
            return ""
        assert self.stored is not None
        for pack, section in self.packs:
            name = pack.name
            fresh = pack.symbol_inputs(section, view, self.stored.context[name], self.stored.wanted[name], paths)
            stored = self.stored.inputs[name]
            for path in sorted(paths):
                part = moved_part(stored.get(path, {}), fresh.get(path, {}))
                if part:
                    return f"a file that changes what a pack reads for its symbol facts ({part})"
        return ""

    def patched(self, view: SymbolView, paths: Collection[str]) -> dict[str, Any] | None:
        """The symbol lookups a patch of `paths` writes, or None when the stored ones stay true:
        the files' reads taken again from the quick link, and, for each module whose read tokens
        that moves, its files' digests again, so a later commit to it compares what is read now.
        Only for a check whose digests were equal (`unsettled`)."""
        if not self.read or self.stored is None or not paths:
            return None
        stored_reads = self.stored.reads()
        reads: dict[str, Any] = {}
        wanted: dict[str, Any] = {}
        inputs: dict[str, Any] = {}
        moved = False
        for pack, section in self.packs:
            name = pack.name
            old = stored_reads[name]
            kept = {path: found for path, found in old.items() if path not in paths}
            kept.update(pack.symbol_reads(section, view, paths))
            reads[name] = kept
            wanted[name] = dict(self.stored.wanted[name])
            inputs[name] = dict(self.stored.inputs[name])
            if kept == old:
                continue
            moved = True
            wanted[name] = wanted_of(kept)
            old_wanted = self.stored.wanted[name]
            modules = {m for m in set(wanted[name]) | set(old_wanted) if wanted[name].get(m) != old_wanted.get(m)}
            files = module_files(view, modules)
            for path in files:
                inputs[name].pop(path, None)
            inputs[name].update(pack.symbol_inputs(section, view, self.stored.context[name], wanted[name], files))
        if not moved:
            return None
        return {SYMBOL_READS: reads, SYMBOL_WANTED: wanted, SYMBOL_INPUTS: inputs}
