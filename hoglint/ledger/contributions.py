"""Summary contributions. Never reuse positions across rule or module order changes."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from hashlib import sha256

import orjson

from hoglint.rules.rule_store import RuleImage, RuleImages

Pair = tuple[str, str]


def packages(modules: dict[str, str], package: Callable[[str], str], images: RuleImages | None) -> dict[str, list[str]]:
    """One graph module contributes one membership even with duplicate paths."""
    if images is None:
        full: dict[str, list[str]] = {}
        for name in sorted(modules):
            if group := package(name):
                full.setdefault(group, []).append(name)
        return full
    image = RuleImage(b"package membership", [-33], images)
    prior = image.read()
    rows: dict[str, list[str]] = orjson.loads(prior) if prior else {}
    labels = {m: package(m) for m in modules}
    seen = set()
    dirty = set()
    for group, entries in list(rows.items()):
        keep = [m for m in entries if labels.get(m) == group]
        seen.update(keep)
        if len(keep) != len(entries):
            dirty.add(group)
            if keep:
                rows[group] = keep
            else:
                del rows[group]
    for name, group in labels.items():
        if group and name not in seen:
            dirty.add(group)
            rows.setdefault(group, []).append(name)
    for group in dirty:
        if group in rows:
            rows[group].sort()
    if dirty or not prior:
        image.publish(orjson.dumps(rows))
    if image.verify and rows != packages(modules, package, None):
        raise AssertionError("incorrect package memberships")
    return rows


def claims(name: str, values: list[Pair], images: RuleImages | None) -> Counter[Pair]:
    """Counts keep an offer present until its last occurrence goes away."""
    if images is None:
        return Counter((package, origin) for package, joined in values for origin in joined.split(",") if origin)
    image = RuleImage(name.encode(), [-34], images)
    data = image.read()
    previous, totals = orjson.loads(data) if data else ([], [])
    result = Counter({(p, o): n for p, o, n in totals})
    blocks = []
    updated = False
    for i in range(max(len(previous), (len(values) + 255) // 256)):
        rows = values[i * 256 : i * 256 + 256]
        stamp = sha256(orjson.dumps(rows)).hexdigest()
        if i < len(previous):
            old, items = previous[i]
            if old == stamp:
                blocks.append(previous[i])
                continue
            for p, o, n in items:
                result[p, o] -= n
                if not result[p, o]:
                    del result[p, o]
        updated = True
        if rows:
            items = claims(name, rows, None)
            result.update(items)
            blocks.append([stamp, [[p, o, n] for (p, o), n in items.items()]])
    if updated:
        image.publish(orjson.dumps((blocks, [[p, o, n] for (p, o), n in result.items()])))
    if image.verify and result != claims(name, values, None):
        raise AssertionError("incorrect offered contributions")
    return result
