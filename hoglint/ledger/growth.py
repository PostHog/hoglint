"""Growth by attribution.

Three scans decide where new debt came from:
- base: base code under the base engine and base policy,
- head_base: head code under the base engine and base policy,
- head: head code under the head engine and head policy.

Sums run per growth key, never one grand total. A growth key may name a label of the line's
source module that the identity does not hold (`src.package` beside `src.module`), so a coupling
removed in one product never pays for a new one in another. More debt in head_base than in base is code
growth and fails. More debt only in head than in head_base is rule growth: better detection found
old debt, so it passes and the change lists it. Less debt in head than in head_base is shrink:
the new engine, policy or environment no longer sees debt that the head code still has. It
passes, and the change lists it with the cause for the DevEx reviewer.

Growth an exception allows: code growth passes, listed for a person's review, when an exception
of the head policy allows every line behind it. The base policy cannot hold that exception, or the
lines would not have grown, so the change adds it; an exception without a reason or a review date
is a problem the check fails on, and owner review of the exceptions file is the person's gate.

Move admission: code growth passes as an admitted move when every coupling behind the new lines
already existed in base, under the renamed modules, with at least the same count. A coupling
carries the rule's `edge.*` identity columns (see `couplings.py`), so new uses bundled into a
move, and a use whose shape changed in the move, still fail. A coupling is any edge the rule's
kinds and contexts read, reported or not: a product file moved into core is an admitted move for
`core-internals`, listed for review, though 0.3.0's lock D blocked it (D135). A cycle rule is the
exception: its couplings are only the edges of the pairs its rows report, so a move never admits a
cycle the base did not report (D151).

Export admission: code growth of a rule with `offered = true` passes, listed for a person's review,
when no witness of a grown line sits in a file the change touches. The code that names the object
is unchanged, so the coupling is old; what made it a finding is an export, which this change adds,
that offers the same object to its source. The change that adds an export does not have to move
every old caller to it. A new caller is in a touched file, so it still fails.

Growth the change's own policy change allows: code growth passes, listed for a person's review,
when the change changes policy and the head scan (head code, head policy) holds no more debt on
the key than the base did. Owner review of the policy files is the gate, not a run under the base
policy (D133, D153). Only when the engine and the environment are the same in both scans of the
head code, so only the policy can explain the difference; a pin bump keeps the growth failing. The
head lines are keyed as head_base keys them: the base growth columns and head_base's module labels
(the head's for a module head_base has no line from), so a policy change that only relabels a line
moves no debt off its key. Labels inside identity columns (a package-pair identity) escape that, so
the head must also report fewer rows of the rule, by at least the rule's growth over these keys: a
relabel or an identity change keeps the rule's total and still fails.

`check` asks the same of a commit: HEAD's scan is the base, HEAD's ledger lines are its debt, and
the lines `moved` names need no person, so `--write-ledger` records them and the hook passes them.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from hoglint.ledger.couplings import Coupling
from hoglint.ledger.errors import EngineError
from hoglint.ledger.file import LineKey, is_level_line, is_removal_line
from hoglint.ledger.scan import GrowthColumns, ModuleLabels, ScanSummary

GrowthKey = tuple[str, tuple[str, ...]]  # (rule, growth columns)


@dataclass(frozen=True, slots=True)
class GrowthItem:
    rule: str
    key: tuple[str, ...]
    before: int
    after: int


@dataclass(frozen=False, slots=True)
class GrowthResult:
    code_growth: list[GrowthItem] = field(default_factory=list)
    rule_growth: list[GrowthItem] = field(default_factory=list)
    admitted_moves: list[GrowthItem] = field(default_factory=list)
    excepted: list[GrowthItem] = field(default_factory=list)
    admitted_exports: list[GrowthItem] = field(default_factory=list)
    policy_allowed: list[GrowthItem] = field(default_factory=list)
    shrink: list[GrowthItem] = field(default_factory=list)
    shrink_causes: list[str] = field(default_factory=list)
    skipped: str = ""

    @property
    def failed(self) -> bool:
        return bool(self.code_growth)


def growth_key(line: LineKey, growth: dict[str, GrowthColumns], labels: ModuleLabels) -> GrowthKey | None:
    """A line's growth key: its identity columns the rule names, and for a (field, index) column
    the field's label of the module at that identity column, as the summary recorded it."""
    rule, identity = line
    columns = growth.get(rule)
    if columns is None:
        if is_level_line(line) or is_removal_line(line):
            return None
        return rule, identity
    out: list[str] = []
    for column in columns:
        if isinstance(column, int):
            if column < len(identity):
                out.append(identity[column])
            continue
        name, index = column
        module = identity[index] if index < len(identity) else ""
        out.append(labels.get(name, {}).get(module, ""))
    return rule, tuple(out)


def sums(lines: dict[LineKey, int], growth: dict[str, GrowthColumns], labels: ModuleLabels) -> dict[GrowthKey, int]:
    out: dict[GrowthKey, int] = {}
    for line, count in lines.items():
        key = growth_key(line, growth, labels)
        if key is not None:
            out[key] = out.get(key, 0) + count
    return out


class Renames:
    """Module renames between base and head, from git's rename detection."""

    def __init__(self, head_to_base: dict[str, str]) -> None:
        self.head_to_base = head_to_base

    def back(self, name: str) -> str:
        """The base name of a head module or symbol (longest renamed module prefix)."""
        head = name
        while head:
            if head in self.head_to_base:
                return self.head_to_base[head] + name[len(head) :]
            head = head.rpartition(".")[0]
        return name

    def modules(self) -> frozenset[str]:
        """Old and new names: the modules whose couplings move admission reads."""
        return frozenset({*self.head_to_base, *self.head_to_base.values()})


class AttributionCheck:
    """`touched` holds the paths the change touches; None leaves export admission out."""

    def __init__(
        self,
        base: ScanSummary,
        head_base: ScanSummary,
        head: ScanSummary,
        renames: Renames,
        touched: frozenset[str] | None = None,
    ) -> None:
        self.base = base
        self.head_base = head_base
        self.head = head
        self.renames = renames
        self.touched = touched
        # Per rule, the witness files of each of its lines: read once for every key of the rule.
        self.witness_paths: dict[str, dict[LineKey, set[str]]] = {}
        self.grown: dict[GrowthKey, list[LineKey]] = {}
        for line, count in head_base.lines.items():
            key = growth_key(line, base.growth, head_base.labels)
            if key is not None and count > base.lines.get(line, 0):
                self.grown.setdefault(key, []).append(line)

    def run(self) -> GrowthResult:
        result = GrowthResult()
        base_sums = sums(self.base.lines, self.base.growth, self.base.labels)
        head_base_sums = sums(self.head_base.lines, self.base.growth, self.head_base.labels)
        allowed = self.head.findings.allowed_keys()
        head_sums = self.head_sums_if_only_policy_changed()
        policy_candidates: list[GrowthItem] = []
        for key, after in sorted(head_base_sums.items()):
            before = base_sums.get(key, 0)
            if after <= before:
                continue
            item = GrowthItem(key[0], key[1], before, after)
            if self.admitted(key):
                result.admitted_moves.append(item)
            elif self.excepted(key, allowed):
                result.excepted.append(item)
            elif self.export_admitted(key):
                result.admitted_exports.append(item)
            elif head_sums is not None and head_sums.get(key, 0) <= before:
                policy_candidates.append(item)
            else:
                result.code_growth.append(item)
        for item in policy_candidates:
            if self.head_drops_rule_growth(item.rule, policy_candidates):
                result.policy_allowed.append(item)
            else:
                result.code_growth.append(item)
        result.code_growth.sort(key=lambda item: (item.rule, item.key))
        result.rule_growth, result.shrink = self.engine_and_policy_change()
        if result.shrink:
            result.shrink_causes = self.head_base.envelope.causes(self.head.envelope)
        return result

    def head_sums_if_only_policy_changed(self) -> dict[GrowthKey, int] | None:
        """The head scan's debt per growth key of head_base, when only the policy differs between
        head_base and head; else None (see the module's docstring)."""
        before, after = self.head_base.envelope, self.head.envelope
        if before.policy == after.policy or before.engine != after.engine or before.framework != after.framework:
            return None
        labels = {
            name: {**self.head.labels.get(name, {}), **self.head_base.labels.get(name, {})}
            for name in set(self.head.labels) | set(self.head_base.labels)
        }
        return sums(self.head.lines, self.base.growth, labels)

    def head_drops_rule_growth(self, rule: str, candidates: list[GrowthItem]) -> bool:
        """Whether the head policy reports at least as many fewer rows of `rule` than head_base as
        the rule's candidate keys grew. A relabel or an identity change moves rows off a key
        without dropping them, so the rule's total stays and the growth fails."""
        grew = sum(item.after - item.before for item in candidates if item.rule == rule)
        head_total = sum(count for (name, _), count in self.head.lines.items() if name == rule)
        head_base_total = sum(count for (name, _), count in self.head_base.lines.items() if name == rule)
        return head_total <= head_base_total - grew

    def moved(self, result: GrowthResult | None = None) -> frozenset[LineKey]:
        """The head lines above their base count that only changed place: their growth key did not
        grow, or it grew as an admitted move or export. `result` is this check's `run`, when the
        caller has it."""
        grew = {(item.rule, item.key) for item in (result or self.run()).code_growth}
        return frozenset(line for key, lines in self.grown.items() if key not in grew for line in lines)

    def admitted(self, key: GrowthKey) -> bool:
        lines = self.grown.get(key, [])
        if not lines:
            return False
        for line in lines:
            couplings = self.head_base.witnesses.get(line, [])
            if not couplings or not all(self.existed(coupling) for coupling in couplings):
                return False
        return True

    def excepted(self, key: GrowthKey, allowed: set[LineKey]) -> bool:
        """Whether an exception of the head policy allows every line that grew under `key`."""
        lines = self.grown.get(key, [])
        return bool(lines) and all(line in allowed for line in lines)

    def export_admitted(self, key: GrowthKey) -> bool:
        """Whether every line that grew under `key` is a row of a rule with `offered = true` whose
        witnesses all sit in files the change does not touch (see the module's docstring)."""
        lines = self.grown.get(key, [])
        if self.touched is None or not lines or key[0] not in self.base.offered:
            return False
        rule = key[0]
        if rule not in self.witness_paths:
            self.witness_paths[rule] = self.head_base.findings.witness_paths(frozenset({rule}))
        paths = self.witness_paths[rule]
        return all(paths.get(line) and not paths[line] & self.touched for line in lines)

    def existed(self, coupling: Coupling) -> bool:
        """Whether a witness coupling of a grown line existed at the base, at least as often. The
        scan that lists the witness counted it; a witness it did not count is an engine error, as
        0 >= 0 would admit it whatever the base held."""
        rule, src, dst, kind, values = coupling
        original = (rule, self.renames.back(src), self.renames.back(dst), kind, values)
        if original == coupling:
            return False
        count = self.head_base.couplings.get(coupling)
        if count is None:
            raise EngineError(f"move admission: the head scan lists witness coupling {coupling} but did not count it")
        return self.base.couplings.get(original, 0) >= count

    def engine_and_policy_change(self) -> tuple[list[GrowthItem], list[GrowthItem]]:
        """Head code under both engines and policies, per growth key of the head policy: debt only
        the head sees (rule growth), and debt only the base engine and policy see (shrink)."""
        head_sums = sums(self.head.lines, self.head.growth, self.head.labels)
        before_sums = sums(self.head_base.lines, self.head.growth, self.head_base.labels)
        grown, shrunk = [], []
        for key in sorted(set(head_sums) | set(before_sums)):
            before, after = before_sums.get(key, 0), head_sums.get(key, 0)
            if after > before:
                grown.append(GrowthItem(key[0], key[1], before, after))
            elif after < before:
                shrunk.append(GrowthItem(key[0], key[1], before, after))
        return grown, shrunk
