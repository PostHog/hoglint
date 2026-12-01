"""What one run gives the four locks (hoglint/ledger/locks.py): every row of the crossings rules
`[locks]` names, with its growth key, source and target packages, offer, site and whether an
exception allows it, and every module of the run by its source package.

Every row is kept, so a rule that is not `counted` keeps its multiplicity. A package's existence
reads every module of the run, never only the modules that have rows.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from hoglint.config.model import RuleSpec
from hoglint.index import Memo
from hoglint.ledger.records import StoredFindings
from hoglint.model import FindingStatus, Graph
from hoglint.rules.engine import RunResult


@dataclass(frozen=True, slots=True)
class LockRule:
    """A crossings rule as the locks read it: its identity and growth key columns by name,
    whether it keeps a ledger (lock C records only the rules that do not), whether lock A judges
    it (`[locks] bypass`), and whether it is judged at the origin (lock D judges only those)."""

    identity: tuple[str, ...]
    key: tuple[str, ...]
    ledger: bool
    bypass: bool = False
    origin: bool = False

    def to_json(self) -> list[Any]:
        return [list(self.identity), list(self.key), self.ledger, self.bypass, self.origin]

    @staticmethod
    def from_json(data: list[Any]) -> LockRule:
        identity, key, ledger, bypass, origin = data
        return LockRule(tuple(identity), tuple(key), bool(ledger), bool(bypass), bool(origin))


@dataclass(frozen=True, slots=True)
class LockRow:
    """One row of a crossings rule: its identity and growth key, its source module and package,
    the symbol it names and that symbol's module and package (`target`), the export name that
    hands the row's origin to its source (`offer`, empty for none), whether its source is core,
    whether an exception allows it, and its site."""

    rule: str
    identity: tuple[str, ...]
    key: tuple[str, ...]
    source: str
    symbol: str
    package: str
    target: str
    dst_module: str
    offer: str
    core: bool
    allowed: bool
    path: str
    line: int

    def to_json(self) -> list[Any]:
        return [
            self.rule,
            list(self.identity),
            list(self.key),
            self.source,
            self.symbol,
            self.package,
            self.target,
            self.dst_module,
            self.offer,
            self.core,
            self.allowed,
            self.path,
            self.line,
        ]

    @staticmethod
    def from_json(data: list[Any]) -> LockRow:
        rule, identity, key, source, symbol, package, target, dst_module, offer, core, allowed, path, line = data
        return LockRow(
            str(rule),
            tuple(identity),
            tuple(key),
            str(source),
            str(symbol),
            str(package),
            str(target),
            str(dst_module),
            str(offer),
            bool(core),
            bool(allowed),
            str(path),
            int(line),
        )

    def site(self) -> str:
        return f"{self.path}:{self.line}" if self.path else self.source


@dataclass(frozen=False, slots=True)
class LockScan:
    """What one run gives the locks: the crossings rules, every row of them, and every module of
    the run by its source package (`[roles] group`), rows or not, so a package's existence never
    depends on its rows."""

    rules: dict[str, LockRule] = field(default_factory=dict)
    rows: list[LockRow] = field(default_factory=list)
    packages: dict[str, list[str]] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "rules": {rule: spec.to_json() for rule, spec in sorted(self.rules.items())},
            "rows": [row.to_json() for row in self.rows],
            "packages": {package: sorted(modules) for package, modules in sorted(self.packages.items())},
        }

    @staticmethod
    def from_json(data: dict[str, Any]) -> LockScan:
        return LockScan(
            {rule: LockRule.from_json(spec) for rule, spec in data.get("rules", {}).items()},
            [LockRow.from_json(row) for row in data.get("rows", [])],
            {package: list(modules) for package, modules in data.get("packages", {}).items()},
        )

    def module_packages(self) -> dict[str, str]:
        return {module: package for package, modules in self.packages.items() for module in modules}


def lock_rule(spec: RuleSpec, bypass: bool) -> LockRule:
    return LockRule(spec.identity, spec.growth_key, spec.ledger, bypass, spec.endpoint == "origin")


class LockRows:
    """Words the rows of a run's crossings rules: each row's key, packages and core flag, from the
    run's labels, read once per module."""

    def __init__(self, result: RunResult) -> None:
        config = result.config
        self.labeler = result.labeler
        self.group = config.roles.group
        self.core = config.locks.core
        self.package = Memo(lambda module: self.label(module, self.group))
        self.is_core = Memo(lambda module: bool(self.core) and all(self.label(module, f) == v for f, v in self.core))

    def label(self, module: str, name: str) -> str:
        return self.labeler.known_text(module, name) or ""

    def row(
        self, name: str, rule: LockRule, identity: tuple[str, ...], allowed: bool, offer: str, stored: Any
    ) -> LockRow:
        """One row of rule `name`; `stored` is its stored findings row, for its site and target."""
        source = identity[rule.identity.index("src.module")]
        key = []
        for column in rule.key:
            if column in rule.identity:
                key.append(identity[rule.identity.index(column)])
            elif column.startswith("src."):
                key.append(self.label(source, column.removeprefix("src.")))
            else:
                key.append("")
        subjects = stored[StoredFindings.SUBJECTS]
        dst_module = subjects[1] if len(subjects) > 1 else ""
        witnesses = stored[StoredFindings.WITNESSES]
        path, line = "", 0
        if witnesses:
            path, line = witnesses[0][StoredFindings.WITNESS_PATH], int(witnesses[0][StoredFindings.WITNESS_LINE])
        return LockRow(
            rule=name,
            identity=identity,
            key=tuple(key),
            source=source,
            symbol=identity[rule.identity.index("dst.symbol")],
            package=self.package(source),
            target=self.package(dst_module) if dst_module else "",
            dst_module=dst_module,
            offer=offer,
            core=self.is_core(source),
            allowed=allowed,
            path=path,
            line=line,
        )


def lock_scan(result: RunResult, graph: Graph, findings: StoredFindings) -> LockScan:
    """The lock scan of a run. A row's status is read from its rule's table, so exceptions applied
    to the run after its findings were stored count (compare's bootstrap does that); its site and
    target module come from the stored row, which `finding_rows` wrote in the run's order. Empty
    when the policy has no `[locks]`."""
    config = result.config
    if not config.locks.crossings:
        return LockScan()
    rules = {name: lock_rule(config.rules[name], name in config.locks.bypass) for name in config.locks.crossings}
    words = LockRows(result)
    rows: list[LockRow] = []
    position = 0
    for name, run in result.runs.items():
        table = run.findings
        count = len(table)
        rule = rules.get(name)
        if rule is not None:
            offers = table.offers()
            for at in range(count):
                stored = findings.rows[position + at]
                if stored[StoredFindings.RULE] != name:
                    raise ValueError(f"the stored findings of {name} are out of the run's order")
                allowed = table.status(at) is FindingStatus.ALLOWED
                rows.append(words.row(name, rule, table.identity(at), allowed, offers[at], stored))
        position += count
    packages: dict[str, list[str]] = {}
    for module in sorted(graph.modules):
        package = words.package(module)
        if package:
            packages.setdefault(package, []).append(module)
    return LockScan(rules, rows, packages)
