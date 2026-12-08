"""The stamp of an evidence document (D150): which commit the scan read, whether the tracked files
it scanned differ from that commit, and one digest of everything the answer was read from.

A consumer compares `head` with `git rev-parse HEAD` of the same checkout. In a CI run of a pull
request that is the merge commit the runner checked out, so that is the commit named here.
"""

from __future__ import annotations

import hashlib
import subprocess
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from hoglint.ledger.listing import SOURCE_SUFFIXES, Listing, StatusEntry, git_env

# Scanned files read at a time, so the bytes of the whole snapshot are never held at once.
READ_CHUNK = 500


def read_head(repo: Path) -> str | None:
    """`git rev-parse HEAD` at `repo`; None when `repo` is no git repository, has no commit yet, or
    git cannot run."""
    try:
        done = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=False, env=git_env()
        )
    except OSError:
        return None
    head = done.stdout.strip()
    return head if done.returncode == 0 and head else None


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

    def read(self, paths: list[str]) -> dict[str, bytes]:
        """path -> the bytes the scan read for it, from the same place: a blob of the snapshot, or
        the working tree file, each through its link. A path whose bytes cannot be read has no entry."""
        found = self.listing.read(paths)
        for path in paths:
            if path in found:
                continue
            on_disk = self.listing.disk_file(path)
            if on_disk is None:
                continue
            with suppress(OSError):
                found[path] = (self.repo / on_disk).read_bytes()
        return found

    def inputs(self, policy: str) -> tuple[str | None, tuple[str, ...]]:
        """The digest of (path, sha256 of its bytes) of every scanned file in the snapshot, sorted
        by path, and the policy digest; None, with the files that cannot be read, when a file
        cannot be read. The hash is sha256 whatever object format the repository uses."""
        paths = sorted((path for path in self.listing.modes if self.scanned(path)), key=str.encode)
        hasher = hashlib.sha256()
        unreadable = []
        for start in range(0, len(paths), READ_CHUNK):
            chunk = paths[start : start + READ_CHUNK]
            found = self.read(chunk)
            for path in chunk:
                data = found.get(path)
                if data is None:
                    unreadable.append(path)
                    continue
                hasher.update(f"{path}\0{hashlib.sha256(data).hexdigest()}\n".encode())
        if unreadable:
            return None, tuple(unreadable)
        hasher.update(f"policy\0{policy}\n".encode())
        return hasher.hexdigest(), ()

    def stamp(self, policy: str) -> Stamp:
        head = read_head(self.repo)
        inputs, unreadable = self.inputs(policy)
        return Stamp(head, None if head is None else self.dirty(), inputs, unreadable)
