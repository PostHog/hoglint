"""Equality: the scan of the code and the ledger file match line by line, with counts.

A new line fails: fix the code, or record a reviewed exception. A stale line fails too, so fixed
debt leaves the file in the same change. A file with conflict markers is judged by nothing but
that: its lines are both sides of a merge, and comparing them with the scan says nothing. A removal record is no scan line, so equality skips it;
removals.py judges records (hoglint/ledger/removals.py).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from hoglint.ledger.file import LedgerFile, LineKey, is_removal_line

# The header problem of a ledger with git's conflict markers; the report words the way out.
CONFLICTED = "the ledger holds git conflict markers"


@dataclass(frozen=True, slots=True)
class LineDiff:
    key: LineKey
    scanned: int
    recorded: int


@dataclass(frozen=False, slots=True)
class EqualityResult:
    new: list[LineDiff] = field(default_factory=list)
    stale: list[LineDiff] = field(default_factory=list)
    header: list[str] = field(default_factory=list)

    @property
    def equal(self) -> bool:
        return not (self.new or self.stale or self.header)

    @property
    def conflicted(self) -> bool:
        return CONFLICTED in self.header


def check_equality(scan: dict[LineKey, int], ledger: LedgerFile, schema: int) -> EqualityResult:
    result = EqualityResult()
    if ledger.conflicted:
        result.header.append(CONFLICTED)
        return result
    if ledger.exists and ledger.schema != schema:
        result.header.append(
            f"ledger schema {ledger.schema} differs from {schema}: the change that moves to the new"
            " schema rewrites the ledger, and its review reads every line"
        )
    result.header.extend(ledger.problems)
    for key in sorted(set(scan) | set(ledger.lines)):
        if is_removal_line(key):
            continue
        scanned = scan.get(key, 0)
        recorded = ledger.lines.get(key, 0)
        if scanned > recorded:
            result.new.append(LineDiff(key, scanned, recorded))
        elif recorded > scanned:
            result.stale.append(LineDiff(key, scanned, recorded))
    return result
