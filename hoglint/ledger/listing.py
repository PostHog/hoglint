"""The files of one snapshot, as git lists them, with no checkout.

- A git tree (a commit's, or the index's captured by `git write-tree`): `TreeListing`, from one
  `git ls-tree -r -z`.
- The working tree (D40): `WorktreeListing`, the index's blobs overlaid with the files
  `git status` reports as modified or untracked. Nothing else on disk is in it: no ignored file,
  no empty directory, and no file behind a `skip-worktree` or `assume-unchanged` bit, whose
  index blob stands for it. Only a reported file is read from disk.

The working tree's git status (`WorktreeStatus`) is read once per process and repo, and holds
the working tree's listing. `check` reads the status to tell whether the working tree holds
HEAD's inputs (sources, declared side inputs, the ledger), so that it can run HEAD's tree
instead. One `git status --porcelain=v2 -uall` answers both.

The engine and every plugin read a snapshot through one of these, and a question whether a
path exists is answered from its list, never from the file system.

A symlink is read as its target (D41): a listing resolves it to the file it leads to inside the
snapshot, through chains, as the operating system would. A link that dangles, loops or leaves
the snapshot is unreadable: a source the extractor cannot read, or a plugin input that fails.
"""

from __future__ import annotations

import os
import stat
import atexit
import shutil
import threading
import subprocess
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import ClassVar

from hoglint.ledger.errors import EngineError, RepoRootError

# The files the engine reads as Python sources.
SOURCE_SUFFIXES = (".py", ".pyi")
SUBMODULE_MODE = "160000"
LINK_MODE = "120000"
DELETED_MODE = "000000"
FILE_MODES = frozenset({"100644", "100755"})
# More links than this in one path is a loop, as the operating system's limit says.
MAX_LINK_HOPS = 40
# Oids asked of `git cat-file --batch` at a time. A request this small fits an empty pipe even
# with SHA-256 ids, so writing it never waits on git, which may be waiting for its output to be read.
BLOB_CHUNK = 200
# The `git cat-file --batch` processes kept open at once, one per repo (`BlobReader`).
READERS_KEPT = 8
# Fields before the path in a porcelain v2 status record, per record kind, and where the working
# tree's file mode sits among them.
FIELDS_BEFORE_PATH = {"1": 8, "2": 9, "u": 10}
WORKTREE_MODE_FIELD = {"1": 5, "2": 5, "u": 6}


# The variables that tie a git process to one repository: git's `local_repo_env`, as
# `git rev-parse --local-env-vars` prints it, without GIT_CONFIG_PARAMETERS and GIT_CONFIG_COUNT,
# which carry `git -c` settings and name no repository. git sets some of them for its hooks
# (GIT_INDEX_FILE, GIT_DIR, GIT_PREFIX), so a hoglint a hook starts inherits them.
REPO_ENV = frozenset(
    {
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_CONFIG",
        "GIT_DIR",
        "GIT_GRAFT_FILE",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_NO_REPLACE_OBJECTS",
        "GIT_OBJECT_DIRECTORY",
        "GIT_PREFIX",
        "GIT_REPLACE_REF_BASE",
        "GIT_SHALLOW_FILE",
        "GIT_WORK_TREE",
    }
)
INDEX_ENV = "GIT_INDEX_FILE"


def git_env(index: bool = False) -> dict[str, str]:
    """This process's environment without `REPO_ENV`, so a git command works on the repository
    `-C` names and nothing else. A checkout made with an inherited GIT_INDEX_FILE writes its files
    into that index: the developer's, when a hook started hoglint.

    With `index`, GIT_INDEX_FILE stays: the readers of the index and the working tree of the
    repo hoglint runs on (`check --index`, `git status`) read the index git hands a hook on
    purpose. Nothing that makes, reads or removes a checkout, or reads a commit or a tree, keeps it."""
    kept = {INDEX_ENV} if index else set()
    return {name: value for name, value in os.environ.items() if name not in REPO_ENV or name in kept}


def git(repo: Path, *args: str, stdin: str | None = None, index: bool = False) -> str:
    """git's output in `repo`; `index` keeps GIT_INDEX_FILE (`git_env`)."""
    return subprocess.run(
        ["git", "-C", str(repo), *args], input=stdin, capture_output=True, text=True, check=True, env=git_env(index)
    ).stdout


def git_bytes(repo: Path, *args: str) -> bytes:
    """`git` for output that is read as bytes, such as a patch whose lines need not be UTF-8."""
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True, env=git_env()).stdout


def records(output: str) -> list[str]:
    """The records of NUL-separated git output (`-z`)."""
    return [record for record in output.split("\0") if record]


@dataclass(frozen=True, slots=True)
class IndexRecord:
    """One entry of `git ls-files -s -z`: a stage other than "0" is one side of a conflict."""

    mode: str
    oid: str
    stage: str
    path: str


def parse_index(output: str) -> list[IndexRecord]:
    """Every record of `git ls-files -s -z` output, in git's order."""
    out = []
    for record in records(output):
        meta, _, path = record.partition("\t")
        mode, oid, stage = meta.split()
        out.append(IndexRecord(mode, oid, stage, path))
    return out


class BlobReader:
    """One `git cat-file --batch` per repo, kept open for every blob a process reads there. Each
    git process that opens the object store pays to open it, and in a repo with many packs that
    is most of the cost of a small read, so a run asks one process instead of one per read. A lock
    lets threads share it. A request that fails closes the process; the next one starts another.
    At most `READERS_KEPT` stay open: the oldest is closed first."""

    open: ClassVar[dict[Path, BlobReader]] = {}
    lock: ClassVar[threading.Lock] = threading.Lock()

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.command = ["git", "-C", str(repo), "cat-file", "--batch"]
        self.process: subprocess.Popen[bytes] | None = None
        self.asking = threading.Lock()

    @staticmethod
    def of(repo: Path) -> BlobReader:
        key = repo.resolve()
        with BlobReader.lock:
            found = BlobReader.open.get(key)
            if found is None:
                while len(BlobReader.open) >= READERS_KEPT:
                    BlobReader.open.pop(next(iter(BlobReader.open))).close()
                found = BlobReader.open[key] = BlobReader(repo)
            return found

    @staticmethod
    def close_all() -> None:
        with BlobReader.lock:
            readers = list(BlobReader.open.values())
            BlobReader.open.clear()
        for reader in readers:
            reader.close()

    def read(self, oids: dict[str, str]) -> dict[str, bytes]:
        """path -> the bytes of its blob, asked a chunk at a time, so no copy of every blob's
        bytes is held besides the result."""
        with self.asking:
            try:
                return self.ask(sorted(oids.items()))
            except BaseException:
                self.close()
                raise

    def started(self) -> subprocess.Popen[bytes]:
        if self.process is None or self.process.poll() is not None:
            self.process = subprocess.Popen(
                self.command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=git_env(),
            )
        return self.process

    def ask(self, pending: list[tuple[str, str]]) -> dict[str, bytes]:
        git = self.started()
        requests, answers = git.stdin, git.stdout
        if requests is None or answers is None:
            raise RuntimeError("git cat-file has no pipes")
        found: dict[str, bytes] = {}
        for start in range(0, len(pending), BLOB_CHUNK):
            chunk = pending[start : start + BLOB_CHUNK]
            try:
                requests.write("".join(f"{oid}\n" for _, oid in chunk).encode())
                requests.flush()
            except BrokenPipeError:
                raise subprocess.CalledProcessError(git.wait(), self.command) from None
            for path, oid in chunk:
                header = answers.readline().decode().split()
                if not header:
                    raise subprocess.CalledProcessError(git.wait(), self.command)
                if header[1:] == ["missing"]:
                    raise EngineError(f"git has no object {oid} for {path}: a partial clone, or a pruned object")
                got, kind, size = header
                if got != oid or kind != "blob":
                    raise RuntimeError(f"git cat-file returned {got} {kind} for {path}")
                payload = answers.read(int(size))
                if len(payload) != int(size) or answers.read(1) != b"\n":
                    raise subprocess.CalledProcessError(git.wait(), self.command)
                found[path] = payload
        return found

    def close(self) -> None:
        git, self.process = self.process, None
        if git is None:
            return
        if git.stdin is not None:
            git.stdin.close()
        if git.stdout is not None:
            git.stdout.close()
        git.wait()


atexit.register(BlobReader.close_all)


def read_blobs(repo: Path, oids: dict[str, str]) -> dict[str, bytes]:
    """path -> the bytes of its blob, from the repo's one `git cat-file --batch` (`BlobReader`)."""
    if not oids:
        return {}
    return BlobReader.of(repo).read(oids)


class Links:
    """The symlinks of one snapshot, followed component by component as the operating system
    follows them, but never out of the snapshot."""

    def __init__(self, modes: dict[str, str], texts: dict[str, str]) -> None:
        self.modes = modes
        self.texts = texts

    def is_link(self, path: str) -> bool:
        return self.modes.get(path) == LINK_MODE

    def target(self, path: str) -> str | None:
        """The regular file `path` leads to; None when a link dangles, loops or leaves the tree."""
        final = self.resolve(path)
        return final if final is not None and self.modes.get(final) in FILE_MODES else None

    def resolve(self, path: str) -> str | None:
        """`path` with each link on the way followed; None when a link loops or leaves the tree.
        A part that is no link is kept as it is, whether the snapshot holds it or not."""
        final, _ = self.walk(path)
        return final

    def walk(self, path: str) -> tuple[str | None, list[str]]:
        """`resolve`, and the links it followed on the way, in order."""
        followed: list[str] = []
        done: list[str] = []
        pending = path.split("/")
        while pending:
            part = pending.pop(0)
            if part in ("", "."):
                continue
            if part == "..":
                if not done:
                    return None, followed
                done.pop()
                continue
            here = "/".join([*done, part])
            if not self.is_link(here):
                done.append(part)
                continue
            followed.append(here)
            text = self.texts[here]
            if len(followed) > MAX_LINK_HOPS or text.startswith("/"):
                return None, followed
            pending = [*text.split("/"), *pending]
        return "/".join(done), followed


class Listing:
    """path -> mode for every file of a snapshot, in git's order, and where each file's bytes
    are: `blobs` holds the regular files read from git's object store by blob oid, `disk` the
    files read from the working tree (a link there by `readlink`), and `link_oids` the links whose
    text a blob holds. A link's bytes are those of the file it leads to; its text is read on the
    first question about a link, for every link at once."""

    def __init__(
        self,
        repo: Path,
        modes: dict[str, str],
        blobs: dict[str, str],
        link_oids: dict[str, str],
        disk: Iterable[str] = (),
    ) -> None:
        self.repo = repo
        self.modes = modes
        self.blobs = blobs
        self.link_oids = link_oids
        self.disk = frozenset(disk)

    @property
    def paths(self) -> list[str]:
        return list(self.modes)

    @cached_property
    def directories(self) -> frozenset[str]:
        out: set[str] = set()
        for path in self.modes:
            parent = path.rpartition("/")[0]
            while parent and parent not in out:
                out.add(parent)
                parent = parent.rpartition("/")[0]
        return frozenset(out)

    def link_texts(self) -> dict[str, str]:
        texts = {path: os.fsdecode(raw) for path, raw in read_blobs(self.repo, self.link_oids).items()}
        for path in self.disk:
            if self.modes[path] != LINK_MODE:
                continue
            try:
                texts[path] = os.readlink(self.repo / path)
            except OSError:
                texts[path] = "/"  # a link that cannot be read leads nowhere
        return texts

    @cached_property
    def links(self) -> Links:
        """The snapshot's links with their texts, read once for every question about a link."""
        return Links(self.modes, self.link_texts())

    @cached_property
    def targets(self) -> dict[str, str | None]:
        """link path -> the regular file it leads to; None when it leads nowhere in the snapshot."""
        return {path: self.links.target(path) for path in self.links.texts}

    def target(self, path: str) -> str | None:
        return self.targets[path] if self.modes.get(path) == LINK_MODE else path

    def blob(self, path: str) -> str | None:
        """The blob oid that holds the bytes of `path`; None when they are on disk, or nowhere."""
        target = self.target(path)
        return self.blobs.get(target) if target is not None else None

    def disk_file(self, path: str) -> str | None:
        """The working tree file that holds the bytes of `path`; None when they are in a blob, or nowhere."""
        target = self.target(path)
        return target if target in self.disk else None

    def holds(self, path: str) -> bool:
        """Whether the snapshot holds `path`, as a file or as a directory with a file in it."""
        return path in self.modes or path in self.directories

    def read(self, paths: Iterable[str]) -> dict[str, bytes]:
        """path -> bytes for each of `paths` whose bytes are in a blob, in one `git cat-file`."""
        oids = {path: oid for path in paths if path in self.modes and (oid := self.blob(path)) is not None}
        return read_blobs(self.repo, oids)

    def write(self, target: Path, paths: Iterable[str], known: Mapping[str, bytes] | None = None) -> list[str]:
        """Writes the paths the snapshot holds under `target`; a path it does not hold is left out.
        `known` holds bytes read before (see `read`); only the other blobs are read now. Returns
        the paths it holds but cannot read, which are left out too."""
        wanted = [path for path in paths if path in self.modes]
        known = known or {}
        found = self.read(path for path in wanted if path not in known)
        made: set[Path] = set()
        unreadable = []
        for path in wanted:
            written = target / path
            if written.parent not in made:
                written.parent.mkdir(parents=True, exist_ok=True)
                made.add(written.parent)
            data = known[path] if path in known else found.get(path)
            if data is not None:
                written.write_bytes(data)
                continue
            on_disk = self.disk_file(path)
            try:
                if on_disk is None:
                    raise FileNotFoundError(path)
                shutil.copyfile(self.repo / on_disk, written)
            except OSError:
                unreadable.append(path)
        return unreadable


class TreeListing(Listing):
    """Every file of one git tree, from one `git ls-tree -r -z`. A tree is immutable, so each one
    is listed at most once per process; a lock makes a thread that asks for a tree another thread
    is listing wait for that listing. Submodules are no files."""

    @staticmethod
    def parse(output: str) -> dict[str, tuple[str, str]]:
        """path -> (mode, blob oid)."""
        entries: dict[str, tuple[str, str]] = {}
        for record in output.split("\0"):
            meta, _, path = record.partition("\t")
            parts = meta.split()
            if len(parts) == 3 and parts[1] == "blob":
                entries[path] = (parts[0], parts[2])
        return entries

    @staticmethod
    def selected(repo: Path, tree: str, paths: list[str]) -> Listing | None:
        """Ask git for exact paths. Unusual pathspecs and links need the complete listing."""
        if not paths or sum(len(os.fsencode(path)) + 1 for path in paths) > 32768:
            return None
        for path in paths:
            if any(part in ("", ".", "..") for part in path.split("/")) or "\0" in path:
                return None
        try:
            output = git(repo, "--literal-pathspecs", "ls-tree", "-z", tree, "--", *paths)
        except (OSError, subprocess.CalledProcessError):
            return None
        entries = TreeListing.parse(output)
        if any(mode == LINK_MODE for mode, _ in entries.values()):
            return None
        modes = {path: mode for path, (mode, _) in entries.items()}
        blobs = {path: oid for path, (_, oid) in entries.items()}
        return Listing(repo, modes, blobs, {})

    @staticmethod
    def of(repo: Path, tree: str) -> TreeListing:
        return TreeListing.ls_tree(repo, tree)

    @staticmethod
    def ls_tree(repo: Path, tree: str) -> TreeListing:
        """`git ls-tree` of one tree, read every time; a run reads each tree once (`Listings`)."""
        entries = TreeListing.parse(git(repo, "ls-tree", "-r", "-z", tree))
        modes = {path: mode for path, (mode, _) in entries.items()}
        blobs = {path: oid for path, (mode, oid) in entries.items() if mode != LINK_MODE}
        links = {path: oid for path, (mode, oid) in entries.items() if mode == LINK_MODE}
        return TreeListing(repo, modes, blobs, links)


class Listings:
    """The tree listings one run reads, by repo and tree id: each tree is listed once per run,
    and the run owns the memo, so nothing outlives it."""

    def __init__(self) -> None:
        self.trees: dict[tuple[Path, str], TreeListing] = {}
        self.lock = threading.Lock()

    def tree(self, repo: Path, tree: str) -> TreeListing:
        key = (repo.resolve(), tree)
        with self.lock:
            found = self.trees.get(key)
            if found is None:
                found = self.trees[key] = TreeListing.ls_tree(repo, tree)
            return found

    def of(self, repo: Path, tree: str = "") -> Listing:
        """The snapshot a build reads: the git tree, or the working tree as git sees it (D40)."""
        return self.tree(repo, tree) if tree else WorktreeListing.of(repo)


@dataclass(frozen=True, slots=True)
class StatusEntry:
    path: str
    staged: bool  # HEAD and the index differ
    unstaged: bool  # the index and the working tree differ, or the file is untracked
    mode: str = ""  # the working tree's file mode; "000000" when deleted there, "" when untracked
    renamed_from: bool = False  # the old path of a rename or a copy
    # The old path of a rename in the working tree: the index still holds it, the working tree no
    # longer does. A rename in the index needs no such mark, and a copy keeps its old path.
    left_worktree: bool = False
    untracked: bool = False  # git does not track the file


def parse_status(records: list[str]) -> list[StatusEntry]:
    out = []
    at = 0
    while at < len(records):
        record = records[at]
        at += 1
        kind = record[0]
        if kind == "?":
            out.append(StatusEntry(record[2:], staged=False, unstaged=True, untracked=True))
            continue
        if kind not in FIELDS_BEFORE_PATH:
            continue
        fields = record.split(" ", FIELDS_BEFORE_PATH[kind])
        change = fields[1]
        staged, unstaged = kind == "u" or change[0] != ".", kind == "u" or change[1] != "."
        entry = StatusEntry(fields[-1], staged, unstaged, fields[WORKTREE_MODE_FIELD[kind]])
        out.append(entry)
        if kind == "2":
            left = change[1] == "R"
            out.append(StatusEntry(records[at], staged, unstaged, renamed_from=True, left_worktree=left))
            at += 1
    return out


def check_root(repo: Path) -> None:
    """The repo root must be the top of a git working tree: `git status` names paths from the
    top, `git ls-files` from where it runs, and the working tree's listing mixes the two."""
    done = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
        env=git_env(),
    )
    top = done.stdout.strip()
    if done.returncode != 0 or not top:
        raise RepoRootError(f"{repo} is not in a git working tree; hoglint needs the top of one as its repo root")
    if Path(top).resolve() != repo.resolve():
        raise RepoRootError(f"{repo} is not the top of its git working tree {top}; run hoglint with --repo {top}")


class WorktreeListing(Listing):
    """The working tree as a snapshot: the index's blobs (`git ls-files -s`, which honours
    GIT_INDEX_FILE), then each file `git status` reports as modified, untracked or in conflict,
    read from disk, and without each file it reports deleted or renamed away in the working
    tree. A link the index holds is read by its blob, one git status reports by `readlink`. One
    per repo per process: the listing of the status the rest of the run reads. `gitlinks` are
    the index's submodule entries, which hold no file of this repo."""

    def __init__(
        self,
        repo: Path,
        modes: dict[str, str],
        blobs: dict[str, str],
        link_oids: dict[str, str],
        disk: Iterable[str] = (),
        gitlinks: Iterable[str] = (),
    ) -> None:
        super().__init__(repo, modes, blobs, link_oids, disk)
        self.gitlinks = frozenset(gitlinks)

    @staticmethod
    def index_entries(repo: Path) -> dict[str, tuple[str, str]]:
        """path -> (mode, blob oid) of stage 0 entries, submodules too; a conflicted path is in
        the status as a file to read from disk."""
        return {
            record.path: (record.mode, record.oid)
            for record in parse_index(git(repo, "ls-files", "-s", "-z", index=True))
            if record.stage == "0"
        }

    @staticmethod
    def mode_on_disk(file: Path) -> str:
        try:
            found = os.lstat(file).st_mode
        except OSError:
            return "100644"  # gone since git status ran: reading it fails, so it is unreadable
        if stat.S_ISLNK(found):
            return LINK_MODE
        return "100755" if found & stat.S_IXUSR else "100644"

    @staticmethod
    def build(repo: Path, status: list[StatusEntry]) -> WorktreeListing:
        entries = WorktreeListing.index_entries(repo)
        gitlinks = [path for path, (mode, _) in entries.items() if mode == SUBMODULE_MODE]
        for path in gitlinks:
            del entries[path]
        dirty: dict[str, str] = {}
        for entry in status:
            if entry.left_worktree:
                entries.pop(entry.path, None)
                continue
            if entry.renamed_from or not entry.unstaged or entry.mode == SUBMODULE_MODE:
                continue
            entries.pop(entry.path, None)
            if entry.mode != DELETED_MODE:
                dirty[entry.path] = entry.mode or WorktreeListing.mode_on_disk(repo / entry.path)
        modes = {**{path: mode for path, (mode, _) in entries.items()}, **dirty}
        blobs = {path: oid for path, (mode, oid) in entries.items() if mode != LINK_MODE}
        links = {path: oid for path, (mode, oid) in entries.items() if mode == LINK_MODE}
        return WorktreeListing(repo, modes, blobs, links, dirty, gitlinks)

    @staticmethod
    def of(repo: Path) -> WorktreeListing:
        return WorktreeStatus.of(repo).listing


class WorktreeStatus:
    """`git status --porcelain=v2 -z --untracked-files=all` of one repo, run at most once per
    process, and the working tree's listing built from it. Both live in one registry, so a test
    that clears it clears both."""

    COMMAND = ("status", "--porcelain=v2", "-z", "--untracked-files=all")
    taken: ClassVar[dict[Path, WorktreeStatus]] = {}

    def __init__(self, repo: Path, records: list[str]) -> None:
        self.repo = repo
        self.records = records
        self.entries = parse_status(records)

    @staticmethod
    def of(repo: Path) -> WorktreeStatus:
        key = repo.resolve()
        status = WorktreeStatus.taken.get(key)
        if status is not None:
            return status
        check_root(repo)
        status = WorktreeStatus.taken[key] = WorktreeStatus(
            repo, records(git(repo, *WorktreeStatus.COMMAND, index=True))
        )
        return status

    @cached_property
    def listing(self) -> WorktreeListing:
        return WorktreeListing.build(self.repo, self.entries)

    def drift(self, is_input: Callable[[str], bool]) -> list[str]:
        """Run inputs where the working tree differs from HEAD, staged or not."""
        return sorted({entry.path for entry in self.entries if is_input(entry.path)})
