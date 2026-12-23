"""Checked rule input tuples and positive answers. The newest image is a hint.

One manifest pins every producer and reader page. Only a matching parent
may supply an incremental proof. Other generations need a full comparison.
"""

from __future__ import annotations

import contextlib
from hashlib import sha256
from typing import Any

import orjson
from compression import zstd

from hoglint.ledger.cache import answer_key
from hoglint.plugins import PackStore


def policy(text: str) -> tuple[bytes, bytes]:
    """The full consumer key and the edge plan without module columns.

    Relisting shifts provider columns. Recompute the module values under
    the new columns and use their delta to wake the old edge readers.
    """
    data = orjson.loads(text)
    for name in ("modules", "module_count", "repeats"):
        data.pop(name, None)
    full = sha256(orjson.dumps(data, option=orjson.OPT_SORT_KEYS)).digest()
    if not data.get("provided"):
        return full, full
    data["provided"] = []
    return full, sha256(orjson.dumps(data, option=orjson.OPT_SORT_KEYS)).digest()


class RuleImages:
    """One pinned manifest for this evaluation. Only commit switches readers.

    Immutable shards can be staged before the next root exists. A racing
    publisher can replace the root without changing any page we already
    named. The normal answer-store pruning policy applies to old content.
    """

    def __init__(self, store: PackStore, engine: str, verify: bool) -> None:
        self.store = store
        self.verify = verify
        self.name = answer_key("rules", engine)
        self.directory: dict[str, dict[str, str]] = {}
        self.changed = False
        self.failed = False
        self.read_bytes = 0
        self.written = 0
        self.lost: set[str] = set()
        try:
            raw = store.read(self.name)
            if raw:
                self.read_bytes += len(raw)
                if sha256(raw[32:]).digest() == raw[:32]:
                    # The directory repeats one hex digest per page, even for unchanged
                    # rules, so `commit` compresses it. A plain JSON directory reads too, so a
                    # store holding one stays valid.
                    body = raw[32:]
                    self.directory = orjson.loads(body if body.startswith(b"{") else zstd.decompress(body))
        except (OSError, ValueError, zstd.ZstdError):
            self.directory = {}

    def get(self, token: str, page: int) -> bytes | None:
        digest = self.directory.get(token, {}).get(str(page))
        if not digest:
            return None
        with contextlib.suppress(OSError):
            data = self.store.read(digest)
            if data:
                self.read_bytes += len(data)
                if sha256(data).hexdigest() == digest:
                    return data
        self.lost.add(digest)
        return None

    def put(self, token: str, page: int, data: bytes) -> None:
        if self.failed or not data:
            return
        try:
            pages = self.directory.setdefault(token, {})
            digest = sha256(data).hexdigest()
            if pages.get(str(page)) == digest and digest not in self.lost:
                return
            self.store.write(digest, data)
            self.written += len(data)
            pages[str(page)] = digest
            self.changed = True
        except OSError:
            self.failed = True

    def commit(self) -> None:
        if self.changed and not self.failed:
            with contextlib.suppress(OSError):
                raw = zstd.compress(orjson.dumps(self.directory, option=orjson.OPT_SORT_KEYS), 1)
                self.store.write(self.name, sha256(raw).digest() + raw)
                self.written += 32 + len(raw)


class RuleImage:
    def __init__(self, key: bytes, indices: list[int], images: RuleImages | None) -> None:
        self.images = images
        self.verify = images is not None and images.verify
        self.token = answer_key(key, orjson.dumps(indices))

    def page(self, number: int) -> bytes | None:
        return self.images.get(self.token, number) if self.images else None

    def read(self) -> bytes | None:
        if self.images is None:
            return None
        return self.page(256) or b""

    def save(self, prepared: Any) -> None:
        self.save_from(prepared.chunks())

    def save_from(self, chunks: list[tuple[int, bytes]]) -> None:
        if self.images is not None:
            for number, data in chunks:
                self.images.put(self.token, number, data)

    def publish(self, data: bytes) -> None:
        if self.images is not None:
            self.images.put(self.token, 256, data)
