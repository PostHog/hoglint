"""An ordered multiset per identity, before ledger acceptance.

Position is local to this run. Rebind the saved winners to today's rows
only if the ordered context and ledger flags still agree. A policy edit
invalidates even negative matches. Expiry never enters the match key.
"""

from __future__ import annotations

from collections import Counter
from hashlib import sha256
from typing import Any

import orjson

from hoglint.core.work import count
from hoglint.ledger.file import LineKey
from hoglint.rules.base import RuleRun, contexts_of
from hoglint.rules.exceptions import ExceptionEntry, ExceptionReport, ExceptionsFile, identity_matches, in_scope
from hoglint.rules.rule_store import RuleImage, RuleImages


def winners(
    entries: list[ExceptionEntry], identity: tuple[str, ...], marks: list[int]
) -> tuple[list[int], int, list[int]]:
    candidates = [e for e in entries if identity_matches(e, identity)]
    first = {test: next((e.index for e in candidates if in_scope(e, test)), -1) for test in (False, True)}
    selected = [first[bool(mark & 2)] for mark in marks]
    amount = sum(mark & 1 for mark, winner in zip(marks, selected, strict=True) if winner < 0)
    return selected, amount, [e.index for e in candidates]


def scope_marks(name: str, run: RuleRun, entries: list[ExceptionEntry], images: RuleImages) -> bytearray:
    table = run.findings
    marks = bytearray(table.ledgerable)
    stamp = sha256(table.source_of.tobytes())
    stamp.update(table.source_at.tobytes())
    stamp.update(orjson.dumps([o.witness_rows for o in table.objects.objects]))
    for n, _source in enumerate(table.sources):
        if n:
            test, source_key = table.taken[n][0].prepare_output(RuleImage(orjson.dumps((name, n)), [-21], images))
            stamp.update(source_key)
            if entries:
                for i, number in enumerate(table.source_of):
                    if number == n:
                        marks[i] |= test[table.source_at[i]] << 1
        elif entries:
            for i, number in enumerate(table.source_of):
                if not number and any("test" in contexts_of(e) for e in table.witnesses(i)):
                    marks[i] |= 2
    table.witness_stamp = stamp.digest()
    return marks


def overlay(
    name: str,
    run: RuleRun,
    entries: list[ExceptionEntry],
    images: RuleImages,
    lines: dict[LineKey, int],
    allows: Counter[int],
) -> None:
    table = run.findings
    image = RuleImage(name.encode(), [-20], images)
    marks = scope_marks(name, run, entries, images)
    policy = orjson.dumps([(e.index, e.key()) for e in entries]).decode()
    stamp = sha256(orjson.dumps((policy, run.spec.counted, run.spec.ledger, table.identities)))
    stamp.update(table.identity_at.tobytes())
    stamp.update(marks)
    key = stamp.digest()
    saved = image.page(0)
    if saved and saved[:32] == key:
        counts, links = orjson.loads(saved[32:])
        for place, number in counts:
            lines[name, table.identities[place]] = number
        for winner, indices in links:
            allows[winner] += len(indices)
            for i in indices:
                table.allow(i)
        count("output_members_reused", len(table))
        count("output_members_changed", 0)
        count("output_exception_reads", 0)
        return
    rebuild(name, run, entries, image, lines, allows, marks, policy, key)


def rebuild(
    name: str,
    run: RuleRun,
    entries: list[ExceptionEntry],
    image: RuleImage,
    lines: dict[LineKey, int],
    allows: Counter[int],
    marks: bytearray,
    policy: str,
    key: bytes,
) -> None:
    table = run.findings
    links: dict[int, list[int]] = {}
    data = image.read()
    before, rows = orjson.loads(data) if data else (None, [])
    prior = {tuple(k): (flags, answer) for k, flags, answer in rows} if before == policy else {}
    members: dict[int, list[int]] = {}
    for row, place in enumerate(table.identity_at):
        members.setdefault(place, []).append(row)
    fresh: list[Any] = []
    reused = changed = 0
    first: list[tuple[int, LineKey, int]] = []
    for place, indices in members.items():
        identity = table.identities[place]
        flags = [marks[i] for i in indices]
        old = prior.get(identity)
        if old is not None and flags == old[0]:
            answer = old[1]
            reused += len(indices)
        else:
            answer = winners(entries, identity, flags)
            changed += len(indices)
        fresh.append((identity, flags, answer))
        selected, amount, _ = answer
        if entries:
            for i, winner in zip(indices, selected, strict=True):
                if winner >= 0:
                    table.allow(i)
                    links.setdefault(winner, []).append(i)
                    allows[winner] += 1
        if amount and run.spec.ledger:
            at = next(i for i in indices if table.counts(i))
            first.append((at, (name, identity), amount if run.spec.counted else 1))
    ordered = sorted(first)
    lines.update((k, value) for _, k, value in ordered)
    counts = [(table.identity_at[i], value) for i, _, value in ordered]
    image.save_from([(0, key + orjson.dumps((counts, list(links.items()))))])
    count("output_members_reused", reused)
    count("output_members_changed", changed)
    count("output_exception_reads", changed if entries else 0)
    if changed or len(prior) != len(fresh):
        image.publish(orjson.dumps((policy, fresh)))


def overlays(
    runs: dict[str, RuleRun], exceptions: ExceptionsFile | None, images: RuleImages
) -> tuple[ExceptionReport, dict[LineKey, int]]:
    entries = exceptions.entries if exceptions else []
    allows: Counter[int] = Counter()
    lines: dict[LineKey, int] = {}
    for name, run in runs.items():
        if len(run.findings):
            overlay(name, run, [e for e in entries if e.rule == name], images, lines, allows)
    report = ExceptionReport(
        [e for e in entries if e.index not in allows],
        list(exceptions.problems) if exceptions else [],
        dict(allows),
    )
    return report, lines
