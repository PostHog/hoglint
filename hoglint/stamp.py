"""The stamp of an evidence document (D150): which commit the scan read, whether the tracked files
it scanned differ from that commit, and one digest of everything the answer was read from.

A consumer compares `head` with `git rev-parse HEAD` of the same checkout. In a CI run of a pull
request that is the merge commit the runner checked out, so that is the commit named here.
"""

from __future__ import annotations

import hashlib
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from hoglint.ledger.listing import SOURCE_SUFFIXES, Listing, StatusEntry


def read_head(repo: Path) -> str | None:
    """`git rev-parse HEAD` at `repo`; None when `repo` is no git repository, has no commit yet, or
    git cannot run."""
    try:
        done = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True)
    except OSError:
        return None
    head = done.stdout.strip()
    return head if done.returncode == 0 and head else None


def blob_id(data: bytes) -> str:
    """The id git gives a blob of these bytes, from the bytes as read: no filter, no line-ending change."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


@dataclass(frozen=True, slots=True)
class Stamp:
    head: str | None
    dirty: bool | None
    inputs: str | None
    # Scanned files whose bytes could not be read; `inputs` is None when there are any.
    unreadable: tuple[str, ...] = ()

    def problems(self) -> list[str]:
        return [f"inputs: cannot read {path}" for path in self.unreadable]

    def fields(self) -> dict[str, str | bool | None]:
        return {"head": self.head, "dirty": self.dirty, "inputs": self.inputs}


class Stamper:
    """The stamp of one run. The scanned files are the Python sources of the snapshot and the
    files a group watches."""

    def __init__(self, repo: Path, listing: Listing, status: Iterable[StatusEntry], watched: set[str]) -> None:
        self.repo = repo
        self.listing = listing
        self.status = list(status)
        self.watched = watched

    def scanned(self, path: str) -> bool:
        return path.endswith(SOURCE_SUFFIXES) or path in self.watched

    def dirty(self) -> bool:
        """Whether a tracked file that is scanned differs from HEAD, staged or not, modified or
        deleted. An untracked file never counts: CI writes caches and generated files before a scan."""
        return any(not entry.untracked and self.scanned(entry.path) for entry in self.status)

    def content_id(self, path: str, changed: set[str]) -> str | None:
        """git's blob id of the bytes of `path` as the scan read them; None when they cannot be read.
        A clean file's id is the index's; a changed file, or a link to one, is read from disk, through
        its link."""
        target = self.listing.target(path)
        if target is None:
            return None
        known = self.listing.blob(path)
        if known is not None and path not in changed and target not in changed:
            return known
        try:
            return blob_id((self.repo / target).read_bytes())
        except OSError:
            return None

    def inputs(self, policy: str) -> tuple[str | None, tuple[str, ...]]:
        """The digest of (path, content id) of every scanned file in the snapshot, sorted by path,
        and the policy digest; None, with the files that cannot be read, when a file cannot be read."""
        changed = {entry.path for entry in self.status if self.scanned(entry.path)}
        hasher = hashlib.sha256()
        unreadable = []
        for path in sorted((path for path in self.listing.modes if self.scanned(path)), key=str.encode):
            content = self.content_id(path, changed)
            if content is None:
                unreadable.append(path)
                continue
            hasher.update(f"{path}\0{content}\n".encode())
        if unreadable:
            return None, tuple(unreadable)
        hasher.update(f"policy\0{policy}\n".encode())
        return hasher.hexdigest(), ()

    def stamp(self, policy: str) -> Stamp:
        head = read_head(self.repo)
        inputs, unreadable = self.inputs(policy)
        return Stamp(head, None if head is None else self.dirty(), inputs, unreadable)
