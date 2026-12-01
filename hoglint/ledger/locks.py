"""The four locks: what a change may not do to the crossings `[locks]` names.

A lock compares two lock scans (`LockScan`) of base code and head code under one engine and one
policy, as growth by attribution does (see `growth.py`), and the base and head ledgers' removal
records. A coupling an exception allows counts for no lock, in every crossings rule with the same
identity columns, and outside the bypass rules neither do rows whose object an export hands to
their source. A lock judges couplings, not statements: an identity (name, module and edge kind,
or what the rule names) is one coupling however many rows make it, also for a `counted` rule.

- A, bypass: a key of a `bypass` rule gains an identity, and the new identity has a row that an
  export offers: the facade hands the same object to this source (`offer`). Judged per new
  identity, so an old offered row never makes a new row out of the export's audience block.
- B, clean package: a source package with no crossing row at the base has one at the head. A
  package new at the head starts at zero; only a whole-package rename keeps the old package's
  count. Moves are never admitted.
- C, won ground: a key of a crossings rule with no ledger that went from rows to none keeps a
  removal record in the ledger. A key with a base record that has no row at the base and rows at
  the head is a comeback, and blocks. The records the head ledger must hold are the base
  ledger's, carried through renames, plus the keys that went to zero. A record is never dropped
  by a tool; a needed comeback is a reviewed exception.
- D, core: a key of core rows of the crossings rules judged at the origin gains an identity the
  base's core rows lack, after renames. At the origin, a product object named through a core
  re-export and the same object named by its product path are one coupling. A product file moved
  into core is no admitted move.

`check --write-ledger` and `compare` ask the same `LockCheck`, so the hook writes what CI expects.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from hoglint.ledger.file import REMOVED_PREFIX
from hoglint.ledger.growth import Renames
from hoglint.ledger.lockscan import LockRow, LockRule, LockScan

RecordKey = tuple[str, tuple[str, ...]]  # (rule, growth key columns): a removal record's key
Coupling = tuple[tuple[str, ...], tuple[str, ...]]  # (identity columns, identity values)
MODULE_COLUMNS = frozenset({"src.module", "dst.symbol", "dst.module"})
TARGET_COLUMNS = frozenset({"dst.symbol", "dst.module"})
# The most rows of one package that lock B names.
ROWS_NAMED = 3


def record_line(key: RecordKey) -> tuple[str, tuple[str, ...]]:
    """A removal record as a ledger line key: `removed:<rule>` and the growth key columns."""
    rule, columns = key
    return REMOVED_PREFIX + rule, columns


def records_of(lines: Iterable[tuple[str, tuple[str, ...]]]) -> set[RecordKey]:
    """The removal records among ledger line keys."""
    return {(rule.removeprefix(REMOVED_PREFIX), columns) for rule, columns in lines if rule.startswith(REMOVED_PREFIX)}


def common_prefixes(old: str, new: str) -> tuple[str, str]:
    """The parts of two dotted names before the longest dotted tail they share."""
    old_parts, new_parts = old.split("."), new.split(".")
    while old_parts and new_parts and old_parts[-1] == new_parts[-1]:
        old_parts.pop()
        new_parts.pop()
    return ".".join(old_parts), ".".join(new_parts)


def package_renames(before: LockScan, after: LockScan, renames: Renames) -> dict[str, str]:
    """Head package -> base package, for each package new at the head that is a whole rename of a
    package gone at the head. Git renames the files that have content; every module of the old
    package, an empty `__init__.py` too, must have its twin under the one prefix those renames
    show."""
    base_of = before.module_packages()
    head_modules = set(after.module_packages())
    out: dict[str, str] = {}
    for package, modules in sorted(after.packages.items()):
        if package in before.packages:
            continue
        pairs = [(renames.back(module), module) for module in modules if renames.back(module) != module]
        olds = {base_of.get(old) for old, _ in pairs}
        if len(olds) != 1 or None in olds:
            continue
        old_package = next(iter(olds))
        if old_package is None or old_package in after.packages:
            continue
        prefixes = {common_prefixes(old, new) for old, new in pairs}
        if len(prefixes) != 1:
            continue
        old_prefix, new_prefix = next(iter(prefixes))
        twins = [new_prefix + module[len(old_prefix) :] for module in before.packages[old_package]]
        if all(module.startswith(old_prefix) for module in before.packages[old_package]) and all(
            twin in head_modules for twin in twins
        ):
            out[package] = old_package
    return out


@dataclass(frozen=True, slots=True)
class LockHit:
    """A head row a lock blocks, and the words of why."""

    lock: str
    row: LockRow
    why: str


@dataclass(frozen=False, slots=True)
class LockResult:
    hits: list[LockHit] = field(default_factory=list)
    expected_records: set[RecordKey] = field(default_factory=set)
    missing_records: list[RecordKey] = field(default_factory=list)
    # Head rows whose identity grew and that no lock blocks: reported to the target's owners.
    new_crossings: list[LockRow] = field(default_factory=list)
    mode: str = ""

    @property
    def failed(self) -> bool:
        return bool(self.hits or self.missing_records)


LOCK_TITLES = {
    "A": "lock A, a new use bypasses an export of the same object (fails)",
    "B": "lock B, a package with no crossing takes its first (fails)",
    "C": "lock C, a removed crossing comes back (fails)",
    "D": "lock D, core takes a new product internal (fails)",
}
# What fixes each lock's hits, once per lock: (safety, text) as a rule's `ways` are written.
LOCK_WAYS = {
    "A": ("safe", "Import the name from the export named: it hands out the same object to this package."),
    "B": (
        "care",
        "Use the facade of the target. If it lacks the operation, add a facade function to the target in this "
        "change that does it in contract types; the owners of the target review that edit.",
    ),
    "C": (
        "care",
        "The package stopped using the name, and the ledger keeps the record. Use the facade of the target. If "
        "the use must come back, add an exception for it; the owners of the target review it, and the record stays.",
    ),
    "D": (
        "care",
        "Add a facade function to the target in this change that does what this code needs, in contract types, "
        "and call it. For a query or a write on a model, exporting the model is no fix.",
    ),
}
MISSING_TITLE = "lock C, removal records the ledger must keep (fails)"
NEW_CROSSINGS_TITLE = "new crossings, by target (for the target's owners; passes)"


class Translation:
    """Head names as base names and back: module columns through git's module renames, the source
    package through whole-package renames."""

    def __init__(self, renames: Renames, packages: dict[str, str]) -> None:
        self.renames = renames
        self.packages = packages
        self.forward_modules = {base: head for head, base in renames.head_to_base.items()}
        self.forward_packages = {base: head for head, base in packages.items()}

    @staticmethod
    def through(mapping: dict[str, str], name: str) -> str:
        """`name` with its longest dotted prefix that `mapping` holds replaced."""
        head = name
        while head:
            if head in mapping:
                return mapping[head] + name[len(head) :]
            head = head.rpartition(".")[0]
        return name

    def back_identity(self, rule: LockRule, identity: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(
            self.renames.back(value) if column in MODULE_COLUMNS else value
            for column, value in zip(rule.identity, identity, strict=False)
        )

    def key(self, rule: LockRule, key: tuple[str, ...], forward: bool) -> tuple[str, ...]:
        """A growth key in base names (`forward` False) or in head names."""
        modules = self.forward_modules if forward else None
        packages = self.forward_packages if forward else self.packages
        out = []
        for column, value in zip(rule.key, key, strict=False):
            if column in TARGET_COLUMNS:
                value = self.through(modules, value) if modules is not None else self.renames.back(value)
            elif column.startswith("src.") and column != "src.module":
                value = packages.get(value, value)
            out.append(value)
        return tuple(out)


class LockCheck:
    """The four locks between a base scan and a head scan. `base_records` are the base ledger's
    removal records, `head_records` the head ledger's; `allowed` the (rule, identity) of head rows
    an exception of the head policy allows, which a base policy run cannot know."""

    def __init__(
        self,
        before: LockScan,
        after: LockScan,
        renames: Renames,
        base_records: set[RecordKey],
        head_records: set[RecordKey],
        allowed: set[tuple[str, tuple[str, ...]]] | None = None,
        mode: str = "",
    ) -> None:
        self.before = before
        self.after = after
        self.rules = {**before.rules, **after.rules}
        self.base_records = base_records
        self.head_records = head_records
        self.mode = mode
        self.translation = Translation(renames, package_renames(before, after, renames))
        base_allowed = self.allowed_couplings(before.rows, set())
        head_allowed = self.allowed_couplings(after.rows, allowed or set())
        self.base_rows = [row for row in before.rows if self.crossing(row, base_allowed)]
        self.head_rows = [row for row in after.rows if self.crossing(row, head_allowed)]

    def coupling(self, row: LockRow) -> Coupling:
        """A row's identity with its column names, whatever rule reads it."""
        return self.rules[row.rule].identity, row.identity

    def allowed_couplings(self, rows: list[LockRow], allowed: set[tuple[str, tuple[str, ...]]]) -> set[Coupling]:
        """The couplings an exception allows. An exception written for one crossings rule allows the
        same coupling in a rule with the same identity columns: a core import that public-surface
        reports and core-internals judges for lock D needs one exception, not two."""
        return {self.coupling(row) for row in rows if row.allowed or (row.rule, row.identity) in allowed}

    def crossing(self, row: LockRow, allowed: set[Coupling]) -> bool:
        """Whether a row counts for the locks: no exception allows its coupling, and, outside the
        bypass rules, no export hands its object to its source. A core re-export of an object the
        facade exports is no internal; past a bypass rule's export, the offer is what lock A judges."""
        return self.coupling(row) not in allowed and (self.rules[row.rule].bypass or not row.offer)

    def result(self) -> LockResult:
        result = LockResult(mode=self.mode)
        result.hits.extend(self.bypasses())
        result.hits.extend(self.clean_packages())
        result.hits.extend(self.comebacks())
        result.hits.extend(self.core_crossings())
        result.expected_records = self.expected_records()
        result.missing_records = sorted(result.expected_records - self.head_records)
        # By coupling: a core import that lock D blocks through core-internals is the same
        # coupling as its public-surface row, which must not be listed as passing.
        seen = {self.coupling(hit.row) for hit in result.hits}
        for row in self.grown_rows(self.head_rows, self.base_rows):
            if self.coupling(row) not in seen:
                seen.add(self.coupling(row))
                result.new_crossings.append(row)
        return result

    def back_identity(self, row: LockRow) -> tuple[str, tuple[str, ...]]:
        return row.rule, self.translation.back_identity(self.rules[row.rule], row.identity)

    def back_key(self, row: LockRow) -> tuple[str, tuple[str, ...]]:
        return row.rule, self.translation.key(self.rules[row.rule], row.key, forward=False)

    def grown(
        self, head: list[LockRow], base: list[LockRow], counts: bool = True
    ) -> dict[tuple[str, tuple[str, ...]], list[LockRow]]:
        """The head rows of each identity the base does not have (renames translated), by
        identity, in row order. An identity is one coupling however many statements make it, so
        one more import or mention of a name a module already uses is no growth. With `counts`,
        only identities in a key whose number of identities rose: a swap inside a key is no
        growth."""
        base_ids = {(row.rule, row.identity) for row in base}
        base_keys = Counter(key for key, _ in {((row.rule, row.key), row.identity) for row in base})
        head_keys = Counter(key for key, _ in {(self.back_key(row), self.back_identity(row)) for row in head})
        by_identity: dict[tuple[str, tuple[str, ...]], list[LockRow]] = {}
        for row in head:
            by_identity.setdefault((row.rule, row.identity), []).append(row)
        out: dict[tuple[str, tuple[str, ...]], list[LockRow]] = {}
        for identity, rows in by_identity.items():
            if self.back_identity(rows[0]) in base_ids:
                continue
            key = self.back_key(rows[0])
            if counts and head_keys[key] <= base_keys[key]:
                continue
            out[identity] = rows
        return out

    def grown_rows(self, head: list[LockRow], base: list[LockRow]) -> list[LockRow]:
        return [rows[0] for rows in self.grown(head, base, counts=False).values()]

    def bypasses(self) -> list[LockHit]:
        """Lock A: a new identity of a rising key with a row an export offers."""
        rules = {rule for rule, spec in self.rules.items() if spec.bypass}
        head = [row for row in self.head_rows if row.rule in rules]
        base = [row for row in self.base_rows if row.rule in rules]
        out = []
        for rows in self.grown(head, base).values():
            offered = [row for row in rows if row.offer]
            if not offered:
                continue
            row = offered[0]
            out.append(
                LockHit(
                    "A",
                    row,
                    f"{row.site()}: {row.symbol} is {row.offer}",
                )
            )
        return out

    def clean_packages(self) -> list[LockHit]:
        """Lock B: a package with rows at the head and none at the base. A package that exists at
        the base is judged by its own count; one new at the head starts at zero unless it is a
        whole rename of a package gone at the head."""
        base_counts = Counter(row.package for row in self.base_rows)
        by_package: dict[str, list[LockRow]] = {}
        for row in self.head_rows:
            by_package.setdefault(row.package, []).append(row)
        out = []
        for package, rows in sorted(by_package.items()):
            if package in self.before.packages:
                before = base_counts[package]
            else:
                before = base_counts[self.translation.packages.get(package, "")]
            if before:
                continue
            rows = sorted(rows, key=lambda row: (row.path, row.line))
            row = rows[0]
            sites = ", ".join(f"{found.site()} ({found.symbol})" for found in rows[:ROWS_NAMED])
            more = f" and {len(rows) - ROWS_NAMED} more" if len(rows) > ROWS_NAMED else ""
            out.append(
                LockHit(
                    "B",
                    row,
                    f"{package} had none at the base; this change adds {sites}{more}",
                )
            )
        return out

    def comebacks(self) -> list[LockHit]:
        """Lock C: a head row on the key of a base record, the key in base names, where the base
        has no row on that key. A key the base already uses came back in an earlier change, so a
        later change does not block on it again. The head ledger is not read, so a change cannot
        drop a record and bring the crossing back."""
        base_keys = {(row.rule, row.key) for row in self.base_rows}
        out = []
        seen: set[tuple[str, tuple[str, ...]]] = set()
        for row in self.head_rows:
            if self.rules[row.rule].ledger or (row.rule, row.identity) in seen:
                continue
            key = self.back_key(row)
            if key not in self.base_records or key in base_keys:
                continue
            seen.add((row.rule, row.identity))
            out.append(
                LockHit(
                    "C",
                    row,
                    f"{row.site()} uses {row.symbol} again ({REMOVED_PREFIX}{row.rule} {' '.join(row.key)})",
                )
            )
        return out

    def core_internals(self, rows: list[LockRow]) -> list[LockRow]:
        """The rows lock D judges: core rows of the crossings rules judged at the origin. There, a
        product object core names through a core re-export and the same object named by its
        product path are one coupling, and a new use through a core re-export is a new one."""
        return [row for row in rows if row.core and self.rules[row.rule].origin]

    def core_crossings(self) -> list[LockHit]:
        """Lock D: core rows of a new identity in a rising key, judged against the base's core rows
        only, so a move from a product into core is no admitted move."""
        head = self.core_internals(self.head_rows)
        base = self.core_internals(self.base_rows)
        out = []
        for rows in self.grown(head, base).values():
            row = rows[0]
            out.append(
                LockHit(
                    "D",
                    row,
                    f"{row.site()} uses {row.symbol}, an internal of {row.target}",
                )
            )
        return out

    def expected_records(self) -> set[RecordKey]:
        """The removal records the head ledger must hold: every base record, and every key of a
        crossings rule with no ledger whose base rows are all gone at the head, renames translated
        first; both in head names."""
        head_keys = {self.back_key(row) for row in self.head_rows}
        gone = {
            (row.rule, row.key)
            for row in self.base_rows
            if not self.rules[row.rule].ledger and (row.rule, row.key) not in head_keys
        }
        out = set()
        for rule, key in self.base_records | gone:
            spec = self.rules.get(rule)
            out.add((rule, self.translation.key(spec, key, forward=True) if spec is not None else key))
        return out


def crossings_by_target(rows: list[LockRow], owners_of: Callable[[str], tuple[str, ...]]) -> list[str]:
    """The new crossings no lock blocks, one line each, by target package, with the owners of the
    target module: what the target's owners read. A product that names another product's object
    through a core re-export makes no crossing row unless a rule judges it at the origin, so it
    may not be here."""
    out = []
    for row in sorted(rows, key=lambda row: (row.target, row.path, row.line)):
        owners = ", ".join(owners_of(row.dst_module)) or "no owners"
        out.append(f"{row.target} [{owners}]: {row.site()} uses {row.symbol} ({row.rule}, from {row.package})")
    return out


def render(result: LockResult, rerun: str, shown: int | None = None, more: str = "") -> list[str]:
    """The lock sections of compare's report. With `shown`, each section shows its first rows and
    names `more`, the command that shows them all."""
    out: list[str] = []
    for lock, title in LOCK_TITLES.items():
        rows = [hit.why for hit in result.hits if hit.lock == lock]
        if not rows:
            continue
        out.append(f"{title} ({len(rows)})")
        out.extend(f"  {row}" for row in rows[:shown])
        if shown is not None and len(rows) > shown:
            out.append(f"  and {len(rows) - shown} more: {more}")
        out.append(f"  fix: {LOCK_WAYS[lock][1]}")
    if result.missing_records:
        out.append(f"{MISSING_TITLE} ({len(result.missing_records)})")
        out.extend(f"  {REMOVED_PREFIX}{rule} {' '.join(key)}" for rule, key in result.missing_records)
        out.append(f"  run `{rerun}`, then stage the ledger. The records only make the policy stricter.")
    return out
