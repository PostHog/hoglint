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


def hash_files(repo: Path, paths: list[str]) -> dict[str, str]:
    """path -> the blob id git would give the file's bytes on disk, from one `git hash-object`.
    A file that cannot be read has no entry."""
    readable = [path for path in paths if (repo / path).is_file()]
    if not readable:
        return {}
    done = subprocess.run(
        ["git", "-C", str(repo), "hash-object", "--stdin-paths"],
        input="".join(f"{path}\n" for path in readable),
        capture_output=True,
        text=True,
        check=True,
    )
    return dict(zip(readable, done.stdout.split(), strict=True))


@dataclass(frozen=True, slots=True)
class Stamp:
    head: str | None
    dirty: bool | None
    inputs: str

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

    def inputs(self, policy: str) -> str:
        """The digest of (path, content id) of every scanned file in the snapshot, sorted by path,
        and the policy digest. A content id is git's blob id of the bytes the scan read; a file
        git reports as changed is read from disk."""
        changed = {entry.path for entry in self.status if self.scanned(entry.path)}
        paths = [path for path in self.listing.modes if self.scanned(path)]
        from_disk = hash_files(self.repo, [path for path in paths if path in changed])
        hasher = hashlib.sha256()
        for path in sorted(paths, key=str.encode):
            content = from_disk.get(path) or self.listing.blob(path) or ""
            hasher.update(f"{path}\0{content}\n".encode())
        hasher.update(f"policy\0{policy}\n".encode())
        return hasher.hexdigest()

    def stamp(self, policy: str) -> Stamp:
        head = read_head(self.repo)
        return Stamp(head, None if head is None else self.dirty(), self.inputs(policy))
