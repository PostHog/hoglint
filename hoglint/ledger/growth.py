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

Retarget admission: code growth passes, listed for a person's review, when the code a source module
names was renamed or split on the target side. It reads the lines of rules whose identity holds
`dst.symbol` and `src.module`: a line with no source module cannot show that the lines it gained and
the lines it lost are the same importer's, and the witnesses that would name it are cut to the
renamed modules, so such a rule's growth fails as code growth. A grown line is a retarget when its
target is a core symbol (def, async def, class) of the head code that the base code does not have,
and the same source module lost lines, under the same rule and the same other identity columns, to
core symbols of the base code that the head code no longer has. Old and new target sit in one
package directory, after git's module renames: a package initializer's own module (a def in
`billing/__init__.py` lives in `billing`), else the parent module. And the lines the source gained on new targets are no more than the
lines it lost on gone ones. A rename with the old name kept as an alias (`charge = charge_card`) is
one: the alias is no core symbol. A target that existed before, a target outside the old one's
package directory, a gone target of another source module, and more uses than before all still
fail. The core symbols come from the head's engine, built only when growth is left to judge.

`check` asks the same of a commit: HEAD's scan is the base, HEAD's ledger lines are its debt, and
the lines `moved` names need no person, so `--write-ledger` records them and the hook passes them.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from hoglint.ledger.couplings import Coupling
from hoglint.ledger.errors import EngineError
from hoglint.ledger.file import LineKey, is_level_line, is_removal_line
from hoglint.ledger.scan import GrowthColumns, ModuleLabels, ScanSummary

GrowthKey = tuple[str, tuple[str, ...]]  # (rule, growth columns)
DST_SYMBOL = "dst.symbol"
SRC_MODULE = "src.module"
# What a retarget's lines are pooled by: (rule, the other identity columns, the package directory).
RetargetGroup = tuple[str, tuple[str, ...], str]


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
    retargets: list[GrowthItem] = field(default_factory=list)
    excepted: list[GrowthItem] = field(default_factory=list)
    admitted_exports: list[GrowthItem] = field(default_factory=list)
    policy_allowed: list[GrowthItem] = field(default_factory=list)
    shrink: list[GrowthItem] = field(default_factory=list)
    shrink_causes: list[str] = field(default_factory=list)
    # The head scan's debt (head code, head policy) on each key growth admits for review, and the
    # base scan's (base code, base policy) on each shrink key: the ends a person reviews, where
    # `before` and `after` are the stages the check compared.
    head_debt: dict[GrowthKey, int] = field(default_factory=dict)
    base_debt: dict[GrowthKey, int] = field(default_factory=dict)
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
        # Built once: `forward` runs per lost line, and a map per call costs seconds at real size.
        self.base_to_head = {base: head for head, base in head_to_base.items()}

    def back(self, name: str) -> str:
        """The base name of a head module or symbol (longest renamed module prefix)."""
        head = name
        while head:
            if head in self.head_to_base:
                return self.head_to_base[head] + name[len(head) :]
            head = head.rpartition(".")[0]
        return name

    def forward(self, name: str) -> str:
        """The head name of a base module or symbol (longest renamed module prefix)."""
        base = name
        while base:
            if base in self.base_to_head:
                return self.base_to_head[base] + name[len(base) :]
            base = base.rpartition(".")[0]
        return name

    def modules(self) -> frozenset[str]:
        """Old and new names: the modules whose couplings move admission reads."""
        return frozenset({*self.head_to_base, *self.head_to_base.values()})


@dataclass(frozen=True, slots=True)
class CoreSymbols:
    """The core's symbols (def, async def, class) of one snapshot by full name, its modules, and
    the modules that are package initializers (`__init__.py`)."""

    names: frozenset[str]
    modules: frozenset[str]
    packages: frozenset[str] = frozenset()

    def module_of(self, name: str) -> str:
        """The module that defines `name`: its longest prefix that is a module, "" for none."""
        module = name.rpartition(".")[0]
        while module and module not in self.modules:
            module = module.rpartition(".")[0]
        return module


class Retargets:
    """What retarget admission reads: each ledgered rule's identity columns under the base policy,
    and the core symbols of base code and of head code, which `symbols` builds when first asked.
    Only a rule whose identity holds both the target and the source module is read."""

    def __init__(
        self, identities: dict[str, tuple[str, ...]], symbols: Callable[[], tuple[CoreSymbols, CoreSymbols]]
    ) -> None:
        self.identities = {
            rule: names for rule, names in identities.items() if DST_SYMBOL in names and SRC_MODULE in names
        }
        self.build = symbols
        self.built: tuple[CoreSymbols, CoreSymbols] | None = None

    def symbols(self) -> tuple[CoreSymbols, CoreSymbols]:
        """(base code's, head code's)."""
        if self.built is None:
            self.built = self.build()
        return self.built


class AttributionCheck:
    """`touched` holds the paths the change touches; None leaves export admission out. `retargets`
    None leaves retarget admission out."""

    def __init__(
        self,
        base: ScanSummary,
        head_base: ScanSummary,
        head: ScanSummary,
        renames: Renames,
        touched: frozenset[str] | None = None,
        retargets: Retargets | None = None,
    ) -> None:
        self.base = base
        self.head_base = head_base
        self.head = head
        self.renames = renames
        self.touched = touched
        self.retargets = retargets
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
        retargeted = self.retargeted([(item.rule, item.key) for item in result.code_growth])
        result.retargets = [item for item in result.code_growth if (item.rule, item.key) in retargeted]
        result.code_growth = [item for item in result.code_growth if (item.rule, item.key) not in retargeted]
        result.code_growth.sort(key=lambda item: (item.rule, item.key))
        result.rule_growth, result.shrink = self.engine_and_policy_change()
        if result.shrink:
            result.shrink_causes = self.head_base.envelope.causes(self.head.envelope)
        self.review_ends(result)
        return result

    def review_ends(self, result: GrowthResult) -> None:
        """The base debt and the head debt of each key a person reviews (`GrowthResult.head_debt`,
        `base_debt`). Growth keys are the base policy's, so the head lines are keyed as head_base
        keys them; shrink keys are the head policy's, so the base lines are keyed by those."""
        reviewed = [
            *result.admitted_moves,
            *result.retargets,
            *result.admitted_exports,
            *result.excepted,
            *result.policy_allowed,
        ]
        if reviewed:
            head_sums = self.head_sums_under_base_keys()
            result.head_debt = {(item.rule, item.key): head_sums.get((item.rule, item.key), 0) for item in reviewed}
        if result.shrink:
            base_sums = sums(self.base.lines, self.head.growth, self.base.labels)
            result.base_debt = {
                (item.rule, item.key): base_sums.get((item.rule, item.key), 0) for item in result.shrink
            }

    def head_sums_if_only_policy_changed(self) -> dict[GrowthKey, int] | None:
        """The head scan's debt per growth key of head_base, when only the policy differs between
        head_base and head; else None (see the module's docstring)."""
        before, after = self.head_base.envelope, self.head.envelope
        if before.policy == after.policy or before.engine != after.engine or before.framework != after.framework:
            return None
        return self.head_sums_under_base_keys()

    def head_sums_under_base_keys(self) -> dict[GrowthKey, int]:
        """The head scan's debt per growth key as head_base keys it: the base growth columns, and
        head_base's module labels (the head's for a module head_base has no line from)."""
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
        grow, or it grew as an admitted move, retarget or export. `result` is this check's `run`, when the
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

    def retargeted(self, keys: list[GrowthKey]) -> set[GrowthKey]:
        """The keys of `keys` whose every grown line is a retarget (see the module's docstring).
        The lines a source gained and lost are pooled per group, and a group passes whole or not
        at all, so a split (one old target, two new) passes when the counts allow it. A group's
        gain counts every grown line on a new target, also one an exception or another allowance
        already passes: it spends the same lost lines. The core symbols are built only when a
        grown line of `keys` has a lost line of its source beside it."""
        if self.retargets is None:
            return set()
        identities = self.retargets.identities
        still = self.head_base_lines_back()
        lost_lines = {
            line: count - still.get(line, 0)
            for line, count in self.base.lines.items()
            if line[0] in identities and count > still.get(line, 0)
        }
        beside = {(rule, self.other_columns(rule, identity)) for rule, identity in lost_lines}
        lines = [
            line
            for key in keys
            for line in self.grown.get(key, [])
            if line[0] in identities and (line[0], self.other_columns(*line)) in beside
        ]
        if not lines:
            return set()
        base, head = self.retargets.symbols()
        gained: dict[RetargetGroup, int] = {}
        every_grown_line = [line for grown in self.grown.values() for line in grown if line[0] in identities]
        for line in every_grown_line:
            group = self.new_target_group(line, base, head)
            if group is not None:
                gained[group] = gained.get(group, 0) + self.head_base.lines[line] - self.base.lines.get(line, 0)
        members: dict[RetargetGroup, list[LineKey]] = {}
        for line in lines:
            group = self.new_target_group(line, base, head)
            if group is not None:
                members.setdefault(group, []).append(line)
        lost: dict[RetargetGroup, int] = {}
        for line, count in lost_lines.items():
            group = self.old_target_group(line, base, head)
            if group is not None and group in gained:
                lost[group] = lost.get(group, 0) + count
        admitted = {line for group, grown in members.items() if gained[group] <= lost.get(group, 0) for line in grown}
        return {key for key in keys if self.grown.get(key) and all(line in admitted for line in self.grown[key])}

    def target(self, line: LineKey) -> str | None:
        """The `dst.symbol` column of a line, None when its identity does not have the columns the
        policy names."""
        rule, identity = line
        names = self.retargets.identities.get(rule, ()) if self.retargets is not None else ()
        if len(names) != len(identity):
            return None
        return identity[names.index(DST_SYMBOL)]

    def other_columns(self, rule: str, identity: tuple[str, ...]) -> tuple[str, ...] | None:
        """A line's identity columns other than `dst.symbol`, with its source module in base names."""
        names = self.retargets.identities.get(rule, ()) if self.retargets is not None else ()
        if len(names) != len(identity):
            return None
        return tuple(
            self.renames.back(value) if name == SRC_MODULE else value
            for name, value in zip(names, identity, strict=True)
            if name != DST_SYMBOL
        )

    def new_target_group(self, line: LineKey, base: CoreSymbols, head: CoreSymbols) -> RetargetGroup | None:
        """The group of a grown line whose target is a core symbol new in the head code, else None."""
        target = self.target(line)
        if target is None or target not in head.names or self.renames.back(target) in base.names:
            return None
        module = head.module_of(target)
        return self.target_group(line, self.renames.back(module), module in head.packages)

    def old_target_group(self, line: LineKey, base: CoreSymbols, head: CoreSymbols) -> RetargetGroup | None:
        """The group of a base line whose target is a core symbol of the base code that the head
        code no longer has, else None."""
        target = self.target(line)
        if target is None or target not in base.names or self.renames.forward(target) in head.names:
            return None
        module = base.module_of(target)
        return self.target_group(line, module, module in base.packages)

    def target_group(self, line: LineKey, module: str, package: bool) -> RetargetGroup | None:
        """(rule, the other identity columns in base names, the target module's package directory);
        None for a plain module with no parent, whose directory is the whole repo. A package
        initializer's directory is its own module: `billing/__init__.py` is `billing`, never the
        parent that holds `payments` too."""
        directory = module if package else module.rpartition(".")[0]
        others = self.other_columns(*line)
        if not directory or others is None:
            return None
        return line[0], others, directory

    def head_base_lines_back(self) -> dict[LineKey, int]:
        """head_base's lines of rules with a target column, in base names: what of a base line the
        head code still has."""
        identities = self.retargets.identities if self.retargets is not None else {}
        out: dict[LineKey, int] = {}
        for (rule, identity), count in self.head_base.lines.items():
            names = identities.get(rule)
            if names is None or len(names) != len(identity):
                continue
            back = tuple(
                self.renames.back(value) if name in (SRC_MODULE, DST_SYMBOL) else value
                for name, value in zip(names, identity, strict=True)
            )
            out[rule, back] = out.get((rule, back), 0) + count
        return out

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
