"""Only syntax crosses snapshots. Resolve paths, merge and validate against the current tree."""

from __future__ import annotations

import json
import tomllib
import datetime
from contextlib import suppress
from typing import Any

from hoglint.ledger.cache import PARSED, AnswerStore, RunStores

tables = AnswerStore(PARSED, __file__)


def encode(value: Any) -> Any:
    # TOML has native dates. Wrapping tables as pairs reserves objects for scalar tags,
    # even when a policy uses a tag as an actual key. Keep floats exact, including inf.
    if isinstance(value, dict):
        return {"table": [[k, encode(v)] for k, v in value.items()]}
    if isinstance(value, list):
        return [encode(v) for v in value]
    if isinstance(value, (datetime.date, datetime.time)):
        return {type(value).__name__: value.isoformat()}
    if isinstance(value, float):
        return {"float": repr(value)}
    return value


def decode(value: Any) -> Any:
    if isinstance(value, list):
        return [decode(v) for v in value]
    if isinstance(value, dict):
        if "table" in value:
            return {k: decode(v) for k, v in value["table"]}
        if "date" in value:
            return datetime.date.fromisoformat(value["date"])
        if "time" in value:
            return datetime.time.fromisoformat(value["time"])
        if "datetime" in value:
            return datetime.datetime.fromisoformat(value["datetime"])
        if "float" in value:
            return float(value["float"])
        raise ValueError("unknown scalar in stored syntax")
    return value


def table(text: str, *, as_json: bool = False) -> dict[str, Any]:
    stores = RunStores.running
    parse = json.loads if as_json else tomllib.loads
    if stores is None or not stores.on(PARSED.name):
        return parse(text)
    key = tables.key("json" if as_json else "toml", text)
    found = tables.get(key)
    if found is not None and found[0] == key:
        return decode(found[1])
    raw = parse(text)
    # Large integers can exceed the wire format.
    with suppress(TypeError, OverflowError, RecursionError):
        tables.put(key, [key, encode(raw)])
    return raw
