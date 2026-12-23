"""The level primitive: which groups pass an ordered level such as Isolated.

A level is specified apart from lint acceptance:
- A group passes when every rule in `requires` ran for it and none of its findings is new.
- Ledgered debt may coexist with the level, except where it is safety-relevant: a finding that
  exists because something did not resolve, an incomplete result, or any finding of a rule in
  `strict` forbids the level even when the ledger accepts it.
- An incomplete result that no group of the level owns (its subjects all sit in core, in no group,
  or in groups `select` leaves out) blocks no group. It is `unowned`: `check` and `compare` count it
  as an unknown of a blocking rule even when its rule is advisory, so a new one blocks its author
  and an old one stays listed.
- Exceptions make a use allowed, so an allowed finding does not count against the group. They
  never remove impact edges; test selection reads edges, not this result.
- A row of a rule in `within_group` counts only when its subjects do not fall in two or more
  groups: a row between two groups is a lint matter only.
- A group claims the level where the outside input `claimed_by` names is narrowed for one of its
  module files. A claiming group that fails the level fails the run, and no ledger line or
  exception accepts that: an input that narrows on a level the group does not hold is never debt.
"""

from __future__ import annotations

import posixpath
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from typing import TYPE_CHECKING, Any

import orjson

from hoglint.config.model import LevelSpec
from hoglint.core.work import count
from hoglint.index import Memo
from hoglint.labels import label_text
from hoglint.model import FindingStatus
from hoglint.plugins import REGISTRY
from hoglint.rules.base import IncompleteItem, RuleRun
from hoglint.rules.findings import FindingTable
from hoglint.rules.rule_store import RuleImage
from hoglint.selectors import State

if TYPE_CHECKING:
    from hoglint.native.labels import NativeLabeler
    from hoglint.rule_inputs import RuleInputs


@dataclass(frozen=True, slots=True)
class Block:
    """One reason a group fails a level: a finding of a required rule, kept as its identity and
    its row, so its message is made only when the reason is shown; or a reason with no finding
    (an incomplete result, a rule that did not run), kept as `text`."""

    rule: str
    why: str = ""
    identity: tuple[str, ...] = ()
    text: str = ""
    table: FindingTable | None = field(default=None, compare=False, repr=False)
    row: int = -1

    def render(self) -> str:
        if self.table is None:
            return self.text
        return f"{self.rule}: {self.why}: {self.table.finding(self.row).message}"


class Reasons(Mapping[str, list[str]]):
    """group -> why it fails, as text. A group's reasons are made when they are read."""

    def __init__(self, blocks: dict[str, list[Block]]) -> None:
        self.blocks = blocks

    def __getitem__(self, group: str) -> list[str]:
        return [block.render() for block in self.blocks[group]]

    def __iter__(self) -> Iterator[str]:
        return iter(self.blocks)

    def __len__(self) -> int:
        return len(self.blocks)


# Why a claiming group that the level does not judge fails its claim.
NOT_JUDGED = "the level's select leaves the group out, so it cannot pass the level it claims"


@dataclass(frozen=False, slots=True)
class LevelResult:
    name: str
    passing: list[str] = field(default_factory=list)
    blocks: dict[str, list[Block]] = field(default_factory=dict)
    # group -> the file that claims the level for it, as the claiming input names it
    claims: dict[str, str] = field(default_factory=dict)
    # why the claims cannot be read; the run fails while it is set
    claim_error: str = ""
    # unknowns of a required rule with subjects, none of them in a group the level judges
    unowned: list[IncompleteItem] = field(default_factory=list)

    @property
    def failing(self) -> Reasons:
        return Reasons(self.blocks)

    def failed_claims(self) -> list[tuple[str, list[str]]]:
        """(group, why it fails the level) of each group that claims the level and does not pass
        it, by group."""
        out = []
        for group in sorted(self.claims):
            if group in self.passing:
                continue
            out.append((group, self.failing[group] if group in self.blocks else [NOT_JUDGED]))
        return out

    @property
    def claim_failed(self) -> bool:
        return bool(self.claim_error) or any(group not in self.passing for group in self.claims)


class LevelEvaluator:
    def __init__(
        self, spec: LevelSpec, labeler: NativeLabeler, runs: dict[str, RuleRun], inputs: RuleInputs | None = None
    ) -> None:
        self.spec = spec
        self.labeler = labeler
        self.runs = runs
        self.inputs = inputs
        self.group_of = Memo(self.find_group)

    def find_group(self, subject: str) -> str | None:
        """The group of a finding's subject, read on the subject's module. A directory without
        `__init__.py` whose module reads no group, such as a layout root just below a package that
        is in no group, is read as the directory itself."""
        labeler = self.labeler
        module = labeler.module_of_symbol(subject)
        value = labeler.field_value(module, self.spec.group_by) if module is not None else None
        if (value is None or value.state is not State.KNOWN) and subject in labeler.namespaces:
            value = labeler.field_value(subject, self.spec.group_by)
        if value is None or value.state is not State.KNOWN:
            return None
        return label_text(value.data)

    def groups(self) -> list[str]:
        return self.labeler.level_groups(self.spec)

    def evaluate(self) -> LevelResult:
        result = LevelResult(self.spec.name)
        reasons: dict[str, list[Block]] = {group: [] for group in self.groups()}
        store = RuleImage(self.spec.name.encode(), [-3], self.inputs.images if self.inputs else None)
        data = store.read()
        previous = orjson.loads(data) if data else {}
        updated: dict[str, Any] = {}
        for rule_id in self.spec.requires:
            run = self.runs.get(rule_id)
            if run is None:
                for why in reasons.values():
                    why.append(Block(rule_id, text=f"{rule_id} did not run"))
                continue
            if data is None:
                self.collect(rule_id, run, reasons, result.unowned)
            else:
                updated[rule_id] = self.route(rule_id, run, reasons, result.unowned, previous.get(rule_id))
        if data is not None:
            if store.verify:
                truth: dict[str, list[Block]] = {g: [] for g in reasons}
                lost: list[IncompleteItem] = []
                for name in self.spec.requires:
                    if name in self.runs:
                        self.collect(name, self.runs[name], truth, lost)
                    else:
                        for blocks in truth.values():
                            blocks.append(Block(name, text=f"{name} did not run"))
                if truth != reasons or lost != result.unowned:
                    raise AssertionError("restored level differs")
            store.publish(orjson.dumps(updated))
        for group, why in sorted(reasons.items()):
            if why:
                result.blocks[group] = why
            else:
                result.passing.append(group)
        if self.spec.claimed_by:
            self.claim(result)
        return result

    def claim(self, result: LevelResult) -> None:
        """The groups that claim the level through `claimed_by`: a module file of the group sits
        in a directory where the input is narrowed."""
        name = str(self.spec.claim_option("adapter"))
        adapter = REGISTRY.coverage_adapters[name]
        if self.inputs is None or self.inputs.files is None:
            result.claim_error = f"no repo root to read the {name} inputs from"
            return
        options = {key: value for key, value in self.spec.claimed_by if key != "adapter"}
        opened = self.inputs.coverage_of(name, options)
        if opened.error:
            # An unreadable claim fails the run, never passes it.
            result.claim_error = f"cannot read the {name} inputs: {opened.error}"
            return
        handle = opened.handle
        by_directory: dict[str, str | None] = {}
        unplaced: list[str] = []
        for module, path in sorted(self.labeler.graph.modules.items()):
            directory = posixpath.dirname(path)
            if directory not in by_directory:
                by_directory[directory] = adapter.narrowed(handle, directory)
            where = by_directory[directory]
            if where is None:
                continue
            group = self.group_of(module)
            if group is None:
                unplaced.append(path)
                continue
            result.claims.setdefault(group, where)
        if unplaced:
            result.claim_error = f"cannot tell the group of {len(unplaced)} narrowed files, such as {unplaced[0]}"

    def route(
        self, rule_id: str, run: RuleRun, reasons: dict[str, list[Block]], unowned: list[IncompleteItem], previous: Any
    ) -> Any:
        """Reuse only row routing. Expand current identities and incomplete text after the fold."""
        table = run.findings
        strict = rule_id in self.spec.strict
        within = rule_id in self.spec.within_group
        flags = [
            (bool(table.unknown[i]), table.status(i), tuple(self.group_of(s) for s in table.subjects(i)))
            for i in range(len(table))
        ]
        subjects = [tuple(self.group_of(s) for s in item.subjects) for item in run.incomplete]
        stamp = sha256(orjson.dumps((list(reasons), strict, within, flags, subjects))).hexdigest()
        if previous and previous[0] == stamp:
            count("level_hits")
            _, active, incomplete = previous
        else:
            active = []
            incomplete = []
            for row, (unknown, status, owners) in enumerate(flags):
                if not (unknown or strict or status is FindingStatus.NEW):
                    continue
                groups = dict.fromkeys(owners)
                if within and len(groups.keys() - {None}) > 1:
                    continue
                active.extend((row, g) for g in groups if g in reasons)
            for names in subjects:
                selected = [g for g in dict.fromkeys(names) if g in reasons] if names else list(reasons)
                incomplete.append(selected)
        for row, group in active:
            why = (
                "unknown"
                if table.unknown[row]
                else "strict, so the ledger does not excuse it"
                if strict
                else "new finding"
            )
            if table.status(row) is FindingStatus.ALLOWED:
                why += "; an exception does not excuse it for a level"
            reasons[group].append(Block(rule_id, why, table.identity(row), table=table, row=row))
        for item, assigned in zip(run.incomplete, incomplete, strict=True):
            if not assigned:
                unowned.append(item)
            for group in assigned:
                reasons[group].append(Block(rule_id, text=f"{rule_id}: incomplete: {item.reason}"))
        return stamp, active, incomplete

    def collect(
        self, rule_id: str, run: RuleRun, reasons: dict[str, list[Block]], unowned: list[IncompleteItem]
    ) -> None:
        strict = rule_id in self.spec.strict
        within_group = rule_id in self.spec.within_group
        table = run.findings
        unknown = table.unknown
        # A ledgered finding blocks only when it is unknown or its rule is strict. An exception
        # allows a finding for lint only: an allowed finding of a strict rule, or an unknown one,
        # still fails the level, which a reader takes as "safe to skip tests".
        for row in range(len(table)):
            status = table.status(row)
            if not (unknown[row] or strict or status is FindingStatus.NEW):
                continue
            why = "unknown" if unknown[row] else "strict, so the ledger does not excuse it" if strict else "new finding"
            if status is FindingStatus.ALLOWED:
                why += "; an exception does not excuse it for a level"
            identity = table.identity(row)
            groups = {self.group_of(subject) for subject in table.subjects(row)}
            if within_group and len(groups - {None}) > 1:
                continue
            for group in groups:
                if group in reasons:
                    reasons[group].append(Block(rule_id, why, identity, table=table, row=row))
        for item in run.incomplete:
            groups = {self.group_of(subject) for subject in item.subjects} if item.subjects else set(reasons)
            owners = [group for group in groups if group in reasons]
            if not owners:
                unowned.append(item)
            for group in owners:
                reasons[group].append(Block(rule_id, text=f"{rule_id}: incomplete: {item.reason}"))
