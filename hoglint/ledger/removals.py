"""What a rule with no ledger has won: removal records and clean packages (`removals = true`).

A rule with `ledger = false` carries no debt, so its rows never block and growth never judges
it. `removals = true` gives such a rule two ratchets, judged between a base scan and a head
scan of the same engine and policy (the head's), and the base ledger's records:

- Removal records (lock C of 0.3.0). A coupling the rule reported at the base and no longer
  reports at the head leaves a record in the ledger, `removed:<rule><TAB><package><TAB><origin>`:
  the source package and the object the code resolved to. A record keys on the resolved
  coupling, not on how the code spells it: another alias, a re-export inside the target, another
  edge kind or an import of the object's module is the same coupling. A head row of a recorded
  coupling that the base did not use is a comeback, and blocks. A record this change adds while
  the head still uses its coupling blocks too (two changes that pass alone, merged together).
- Clean packages (lock B of 0.3.0). A source package with no row of the rule at the base has
  none at the head. A row an exception allows at the base still counts, and so does one the
  rule could not tell (an unresolved end): neither is zero. A package new at the head starts at
  zero, unless it is a whole-package rename of a package gone at the head. Moves are never
  admitted: a file with rows moved into a clean package blocks.

The records the head ledger must hold are the base ledger's, carried through module renames
(the origin's module) and whole-package renames (the source package), plus the couplings that
went away. A coupling that leaves the rule because an export now offers its object is still
there: it is a row of a rule with `offered = true` (`present`), and leaves no record. Retention is judged against the base ledger, stored history, never against the head
ledger, so a change that drops a record and brings the coupling back still fails. A record whose
object is gone stays: canonical resolution is no permanent object identity, and an object that
comes back under the same name is the same coupling to the ledger. No tool drops a record; a
needed comeback is a reviewed exception, which must name every identity column of the rule.

`check --write-ledger` and `compare` ask the same `RemovalCheck`, so the hook writes what CI expects.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any

from hoglint.index import Memo
from hoglint.ledger.file import REMOVED_PREFIX, LineKey
from hoglint.ledger.records import StoredFindings
from hoglint.model import FindingStatus, Graph
from hoglint.output import Section
from hoglint.rules.engine import RunResult

if TYPE_CHECKING:
    from hoglint.ledger.growth import Renames

RecordKey = tuple[str, str, str]  # (rule, source package, origin): a removal record
# The most rows of one package that a clean-package hit names.
ROWS_NAMED = 3


def record_line(key: RecordKey) -> LineKey:
    """A removal record as a ledger line key."""
    rule, package, origin = key
    return REMOVED_PREFIX + rule, (package, origin)


def records_of(lines: Iterable[LineKey]) -> set[RecordKey]:
    """The removal records among ledger line keys. A line of another shape (0.3.0 wrote growth
    key columns) is no record of this form."""
    out: set[RecordKey] = set()
    for rule, columns in lines:
        if rule.startswith(REMOVED_PREFIX) and len(columns) == 2:
            out.add((rule.removeprefix(REMOVED_PREFIX), columns[0], columns[1]))
    return out


def prefixes(name: str) -> Iterator[str]:
    """`name` and each dotted name above it, longest first."""
    while name:
        yield name
        name = name.rpartition(".")[0]


def covered(key: RecordKey, used: set[RecordKey]) -> bool:
    """Whether a row with a key in `used` uses the coupling `key`: the same rule and package, and
    the object itself or a module or package above it, through which the code reaches it."""
    rule, package, origin = key
    return any((rule, package, prefix) in used for prefix in prefixes(origin))


class RecordIndex:
    """Records by rule, package and each dotted prefix of their origin: the records a row's key
    uses (`covered`) in one lookup per key, however many records there are."""

    def __init__(self, records: Iterable[RecordKey]) -> None:
        self.by_prefix: dict[RecordKey, list[RecordKey]] = {}
        for record in records:
            rule, package, origin = record
            for prefix in prefixes(origin):
                self.by_prefix.setdefault((rule, package, prefix), []).append(record)

    def used(self, keys: Iterable[RecordKey]) -> set[RecordKey]:
        out: set[RecordKey] = set()
        for key in keys:
            out.update(self.by_prefix.get(key, ()))
        return out


@dataclass(frozen=True, slots=True)
class RemovalRow:
    """One row of a rule with removal records: its source module and package, the objects its
    edge resolves to (`origins`), the name it reports, that name's module and package, whether
    an exception allows it, and its site."""

    rule: str
    identity: tuple[str, ...]
    source: str
    package: str
    origins: tuple[str, ...]
    symbol: str
    target: str
    dst_module: str
    allowed: bool
    path: str
    line: int

    def to_json(self) -> list[Any]:
        return [
            self.rule,
            list(self.identity),
            self.source,
            self.package,
            list(self.origins),
            self.symbol,
            self.target,
            self.dst_module,
            self.allowed,
            self.path,
            self.line,
        ]

    @staticmethod
    def from_json(data: list[Any]) -> RemovalRow:
        rule, identity, source, package, origins, symbol, target, dst_module, allowed, path, line = data
        return RemovalRow(
            str(rule),
            tuple(identity),
            str(source),
            str(package),
            tuple(origins),
            str(symbol),
            str(target),
            str(dst_module),
            bool(allowed),
            str(path),
            int(line),
        )

    def site(self) -> str:
        return f"{self.path}:{self.line}" if self.path else self.source

    def keys(self) -> list[tuple[str, str, str]]:
        """(rule, package, origin) per object the row resolves to; the name it reports when its
        edge resolves to nothing."""
        return [(self.rule, self.package, origin) for origin in self.origins or (self.symbol,)]


@dataclass(frozen=True, slots=True)
class RemovalScan:
    """What one run gives the removal records: every row of each rule with `removals`, the
    couplings (source package, origin) of the rules with `offered = true` (`present`), and every
    module of the run by its source package (`[roles] group`), rows or not, so a package's
    existence never depends on its rows."""

    rules: tuple[str, ...] = ()
    rows: list[RemovalRow] = field(default_factory=list)
    packages: dict[str, list[str]] = field(default_factory=dict)
    present: frozenset[tuple[str, str]] = frozenset()

    def to_json(self) -> dict[str, Any]:
        return {
            "rules": list(self.rules),
            "rows": [row.to_json() for row in self.rows],
            "packages": {package: sorted(modules) for package, modules in sorted(self.packages.items())},
            "present": sorted(list(pair) for pair in self.present),
        }

    @staticmethod
    def from_json(data: dict[str, Any]) -> RemovalScan:
        return RemovalScan(
            tuple(data.get("rules", ())),
            [RemovalRow.from_json(row) for row in data.get("rows", [])],
            {package: list(modules) for package, modules in data.get("packages", {}).items()},
            frozenset((package, origin) for package, origin in data.get("present", [])),
        )

    def module_packages(self) -> dict[str, str]:
        return {module: package for package, modules in self.packages.items() for module in modules}


def removal_scan(result: RunResult, graph: Graph, findings: StoredFindings) -> RemovalScan:
    """The removal scan of a run. A row's status is read from its rule's table; its site and
    target module come from the stored row, which `finding_rows` wrote in the run's order. Empty
    when no rule has `removals`."""
    config = result.config
    names = tuple(name for name, spec in config.rules.items() if spec.removals)
    if not names:
        return RemovalScan()
    labeler = result.labeler
    group = config.roles.group
    package = Memo(lambda module: labeler.known_text(module, group) or "")
    offered = {name for name, spec in config.rules.items() if spec.offered and "src.module" in spec.identity}
    rows: list[RemovalRow] = []
    present: set[tuple[str, str]] = set()
    position = 0
    for name, run in result.runs.items():
        table = run.findings
        count = len(table)
        origins = table.origins() if name in offered or name in names else []
        if name in offered:
            source_at = config.rules[name].identity.index("src.module")
            for at, joined in enumerate(origins):
                source = package(table.identity(at)[source_at])
                present.update((source, origin) for origin in joined.split(",") if origin)
        if name in names:
            spec = config.rules[name]
            source_at = spec.identity.index("src.module")
            symbol_at = spec.identity.index("dst.symbol") if "dst.symbol" in spec.identity else -1
            for at in range(count):
                stored = findings.rows[position + at]
                if stored[StoredFindings.RULE] != name:
                    raise ValueError(f"the stored findings of {name} are out of the run's order")
                identity = table.identity(at)
                subjects = stored[StoredFindings.SUBJECTS]
                dst_module = subjects[1] if len(subjects) > 1 else ""
                witnesses = stored[StoredFindings.WITNESSES]
                path, line = "", 0
                if witnesses:
                    path = witnesses[0][StoredFindings.WITNESS_PATH]
                    line = int(witnesses[0][StoredFindings.WITNESS_LINE])
                source = identity[source_at]
                rows.append(
                    RemovalRow(
                        rule=name,
                        identity=identity,
                        source=source,
                        package=package(source),
                        origins=tuple(origin for origin in origins[at].split(",") if origin),
                        symbol=identity[symbol_at] if symbol_at >= 0 else "",
                        target=package(dst_module) if dst_module else "",
                        dst_module=dst_module,
                        allowed=table.status(at) is FindingStatus.ALLOWED,
                        path=path,
                        line=line,
                    )
                )
        position += count
    packages: dict[str, list[str]] = {}
    for module in sorted(graph.modules):
        found = package(module)
        if found:
            packages.setdefault(found, []).append(module)
    return RemovalScan(names, rows, packages, frozenset(present))


def common_prefixes(old: str, new: str) -> tuple[str, str]:
    """The parts of two dotted names before the longest dotted tail they share."""
    old_parts, new_parts = old.split("."), new.split(".")
    while old_parts and new_parts and old_parts[-1] == new_parts[-1]:
        old_parts.pop()
        new_parts.pop()
    return ".".join(old_parts), ".".join(new_parts)


def package_renames(before: RemovalScan, after: RemovalScan, renames: Renames) -> dict[str, str]:
    """Head package -> base package, for each package new at the head that is a whole rename of a
    package gone at the head. Git renames the files that have content; every module of the old
    package, an empty `__init__.py` too, must have its twin under the one prefix those renames
    show."""
    if not renames.head_to_base:
        return {}
    base_of = before.module_packages()
    head_modules = set(after.module_packages())
    out: dict[str, str] = {}
    for package, modules in sorted(after.packages.items()):
        if package in before.packages:
            continue
        backs = [(renames.back(module), module) for module in modules]
        pairs = [(old, new) for old, new in backs if old != new]
        olds = {base_of.get(old) for old, _ in pairs}
        if len(olds) != 1:
            continue
        old_package = next(iter(olds))
        if old_package is None or old_package in after.packages:
            continue
        splits = {common_prefixes(old, new) for old, new in pairs}
        if len(splits) != 1:
            continue
        old_prefix, new_prefix = next(iter(splits))
        twins = [new_prefix + module[len(old_prefix) :] for module in before.packages[old_package]]
        if all(module.startswith(old_prefix) for module in before.packages[old_package]) and all(
            twin in head_modules for twin in twins
        ):
            out[package] = old_package
    return out


@dataclass(frozen=True, slots=True)
class RemovalHit:
    """A head row a ratchet blocks, and the words of why. `kind` is `comeback`, `record` (a
    record this change adds names a coupling the head still uses) or `clean`."""

    kind: str
    row: RemovalRow
    why: str

    def to_json(self) -> dict[str, Any]:
        row = self.row
        return {
            "rule": row.rule,
            "identity": list(row.identity),
            "package": row.package,
            "symbol": row.symbol,
            "target": row.target,
            "path": row.path,
            "line": row.line,
        }


@dataclass(frozen=False, slots=True)
class RemovalResult:
    hits: list[RemovalHit] = field(default_factory=list)
    expected_records: set[RecordKey] = field(default_factory=set)
    missing_records: list[RecordKey] = field(default_factory=list)
    # Head rows of a coupling the base did not have that nothing blocks: listed for the target's owners.
    new_rows: list[RemovalRow] = field(default_factory=list)

    @property
    def failed(self) -> bool:
        return bool(self.hits or self.missing_records)


# The key of each kind of hit's section in compare's JSON.
HIT_SECTIONS = {"comeback": "removal_comebacks", "record": "removal_records_in_use", "clean": "clean_package_hits"}
HIT_TITLES = {
    "comeback": "a coupling the ledger records as removed comes back (fails)",
    "record": "a removal record this change adds names a coupling the code still has (fails)",
    "clean": "a package with no row of the rule takes its first (fails)",
}
# What fixes each kind of hit, once per kind: (safety, text) as a rule's `ways` are written.
HIT_WAYS = {
    "comeback": (
        "care",
        "The package stopped using this object, and the ledger keeps the record. Use the export of the target. "
        "If the use must come back, add an exception that names every identity column of the row; the record stays.",
    ),
    "record": (
        "care",
        "Another change brought the coupling back while this one recorded its removal. Remove the use, or "
        "add an exception for it that names every identity column.",
    ),
    "clean": (
        "care",
        "Use the export of the target. If it lacks the operation, add a function to the target's export in this "
        "change that does it in contract types.",
    ),
}
MISSING_TITLE = "removal records the ledger must keep (fails)"
NEW_ROWS_TITLE = "new crossings, by target (for the target's owners; passes)"


class Translation:
    """Base names of head rows: the origin through git's module renames, the source package
    through whole-package renames."""

    def __init__(self, renames: Renames, packages: dict[str, str]) -> None:
        self.renames = renames
        self.packages = packages
        self.forward_modules = {base: head for head, base in renames.head_to_base.items()}
        self.forward_packages = {base: head for head, base in packages.items()}

    def forward_origin(self, origin: str) -> str:
        """`origin` with its longest renamed module prefix in its head name."""
        for head in prefixes(origin):
            if head in self.forward_modules:
                return self.forward_modules[head] + origin[len(head) :]
        return origin

    def back_coupling(self, package: str, origin: str) -> tuple[str, str]:
        return self.packages.get(package, package), self.renames.back(origin)

    def back(self, key: RecordKey) -> RecordKey:
        rule, package, origin = key
        return rule, *self.back_coupling(package, origin)

    def forward(self, key: RecordKey) -> RecordKey:
        rule, package, origin = key
        return rule, self.forward_packages.get(package, package), self.forward_origin(origin)


class RemovalCheck:
    """Removal records and clean packages between a base scan and a head scan, both under the
    head's engine and policy. `base_records` are the base ledger's removal records, `head_records`
    the head ledger's."""

    def __init__(
        self,
        before: RemovalScan,
        after: RemovalScan,
        renames: Renames,
        base_records: set[RecordKey],
        head_records: set[RecordKey],
    ) -> None:
        self.before = before
        self.after = after
        self.base_records = base_records
        self.head_records = head_records
        self.translation = Translation(renames, package_renames(before, after, renames))
        self.head_rows = [row for row in after.rows if not row.allowed]

    def result(self) -> RemovalResult:
        result = RemovalResult()
        result.hits.extend(self.comebacks())
        result.hits.extend(self.added_records_in_use())
        result.hits.extend(self.clean_packages())
        result.expected_records = self.expected_records()
        result.missing_records = sorted(result.expected_records - self.head_records)
        blocked = {(hit.row.rule, hit.row.identity) for hit in result.hits}
        base_ids = {(row.rule, row.identity) for row in self.before.rows}
        seen: set[tuple[str, tuple[str, ...]]] = set()
        for row in self.head_rows:
            identity = (row.rule, row.identity)
            if identity in blocked or identity in seen or self.back_identity(row) in base_ids:
                continue
            seen.add(identity)
            result.new_rows.append(row)
        return result

    def back_identity(self, row: RemovalRow) -> tuple[str, tuple[str, ...]]:
        return row.rule, tuple(self.translation.renames.back(value) for value in row.identity)

    def record_hits(self, kind: str, uses: Callable[[RemovalRow], set[RecordKey]], why: str) -> list[RemovalHit]:
        """A hit of `kind` per head row identity whose row uses a record `uses` gives,
        named by the first of them."""
        out = []
        seen: set[tuple[str, tuple[str, ...]]] = set()
        for row in self.head_rows:
            hit = sorted(uses(row))
            if not hit or (row.rule, row.identity) in seen:
                continue
            seen.add((row.rule, row.identity))
            _, package, origin = hit[0]
            record = f"{REMOVED_PREFIX}{row.rule} {package} {origin}"
            out.append(RemovalHit(kind, row, why.format(site=row.site(), origin=origin, record=record)))
        return out

    def comebacks(self) -> list[RemovalHit]:
        """A head row that uses a base record, where no base row uses it. A coupling the base
        already uses came back in an earlier change, so a later change does not block on it again.
        The head ledger is not read, so a change cannot drop a record and bring the coupling back."""
        index = RecordIndex(self.base_records)
        in_use = index.used(key for row in self.before.rows for key in row.keys())
        return self.record_hits(
            "comeback",
            lambda row: index.used(self.translation.back(key) for key in row.keys()) - in_use,
            "{site} uses {origin} again ({record})",
        )

    def added_records_in_use(self) -> list[RemovalHit]:
        """A head row that uses a record the head ledger holds and the base ledger does not: two
        changes that each pass alone, one removing the last use and one adding a use, merged."""
        index = RecordIndex(self.head_records - {self.translation.forward(key) for key in self.base_records})
        return self.record_hits(
            "record",
            lambda row: index.used(row.keys()),
            "{site} uses {origin}, which the ledger records as removed ({record})",
        )

    def clean_packages(self) -> list[RemovalHit]:
        """A package, per rule, with rows at the head and none at the base. A package that exists
        at the base is judged by its own count; one new at the head starts at zero unless it is a
        whole rename of a package gone at the head."""
        base_counts = Counter((row.rule, row.package) for row in self.before.rows)
        by_package: dict[tuple[str, str], list[RemovalRow]] = {}
        for row in self.head_rows:
            by_package.setdefault((row.rule, row.package), []).append(row)
        out = []
        for (rule, package), package_rows in sorted(by_package.items()):
            if package in self.before.packages:
                before = base_counts[(rule, package)]
            else:
                before = base_counts[(rule, self.translation.packages.get(package, ""))]
            if before:
                continue
            rows = sorted(package_rows, key=lambda row: (row.path, row.line))
            sites = ", ".join(f"{found.site()} ({found.symbol})" for found in rows[:ROWS_NAMED])
            more = f" and {len(rows) - ROWS_NAMED} more" if len(rows) > ROWS_NAMED else ""
            out.append(
                RemovalHit("clean", rows[0], f"{package} had no {rule} row at the base; this change adds {sites}{more}")
            )
        return out

    def expected_records(self) -> set[RecordKey]:
        """The records the head ledger must hold, in head names: every base record, and every
        coupling of a base row that no head row uses, renames translated first. A head row uses a
        coupling as a comeback does (`covered`): an import of the object's module still uses it. A
        coupling an export now offers must be that very object (`present`)."""
        head_keys = {self.translation.back(key) for row in self.after.rows for key in row.keys()}
        present = {self.translation.back_coupling(package, origin) for package, origin in self.after.present}
        gone = {
            key
            for row in self.before.rows
            for key in row.keys()
            if not covered(key, head_keys) and (key[1], key[2]) not in present
        }
        return {self.translation.forward(key) for key in self.base_records | gone}


def rows_by_target(
    rows: list[RemovalRow], owners_of: Callable[[str], tuple[str, ...]]
) -> list[tuple[str, dict[str, Any]]]:
    """The new rows nothing blocks, one line each with its data, by target package, with the
    owners of the target module: what the target's owners read."""
    out = []
    for row in sorted(rows, key=lambda row: (row.target, row.path, row.line)):
        owners = owners_of(row.dst_module)
        text = f"{row.target} [{', '.join(owners) or 'no owners'}]: {row.site()} uses {row.symbol} ({row.rule}, from {row.package})"
        data = {
            "target": row.target,
            "owners": list(owners),
            "rule": row.rule,
            "package": row.package,
            "symbol": row.symbol,
            "source": row.source,
            "path": row.path or None,
            "line": row.line if row.path else None,
        }
        out.append((text, data))
    return out


def hits_json(hits: list[RemovalHit]) -> list[dict[str, Any]]:
    return [hit.to_json() for hit in hits]


def removal_sections(result: RemovalResult, rerun: str) -> list[Section]:
    """compare's sections of the removal hits, a section per kind with its fix, and of the
    records the ledger must keep, with the command that writes them. Each section shows only
    when it has a row."""
    out = []
    for kind, title in HIT_TITLES.items():
        hits = [hit for hit in result.hits if hit.kind == kind]
        rows = [hit.why for hit in hits]
        tail = (f"fix: {HIT_WAYS[kind][1]}",)
        out.append(
            Section(HIT_SECTIONS[kind], title, rows, partial(hits_json, hits), fails=True, tail=tail, hide_empty=True)
        )
    missing = result.missing_records
    out.append(
        Section(
            "missing_removal_records",
            MISSING_TITLE,
            [f"{REMOVED_PREFIX}{rule} {package} {origin}" for rule, package, origin in missing],
            lambda: [{"rule": rule, "package": package, "origin": origin} for rule, package, origin in missing],
            fails=True,
            tail=(f"run `{rerun}`, then stage the ledger. The records only make the policy stricter.",),
            cut=False,
            hide_empty=True,
        )
    )
    return out
