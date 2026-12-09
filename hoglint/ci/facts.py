"""`hoglint ci facts`: carry the fact databases from one CI run to another.

Hoglint keeps per-file facts in one SQLite database per engine build,
`<cache root>/facts/<facts id>-l<layout>.sqlite` (hoglint/native/factdb.py). A row is keyed by the
extract config id and the file's git blob id, so a database from an older tree still answers for
every unchanged file, and a changed file misses and is extracted again. `facts/` is the only store
that may be copied to another machine: the other stores are checked only against the reads their
writer declared, and `extractors/` and `engines/` hold binaries that a lookup runs.

`stage` copies each database into a directory to upload, with SQLite's backup API, which gives a
consistent copy that includes the pages still in the write-ahead log.

`install` takes a zip of such a directory and treats it as untrusted, so it is never unpacked into
the workspace or the cache root. Every member must be a regular file named `facts/<database name>`
and the whole archive must stay under a size cap, or nothing is used. The databases go into a
staging directory first. Each one is copied to a temporary name in the root, must pass `PRAGMA
quick_check` there, and is then linked to its database name, which fails when the name exists,
so a copy that stops half way leaves no live database and a database another process created
meanwhile is never replaced. A database that fails is dropped, and the run extracts its facts again.
A failed install never fails the CI step: it costs a cold scan, and says so in one line.

A checksum finds damage, not a forged database, so trust comes from the writer: the workflow
decides which run may write the archive and which may read it.
"""

from __future__ import annotations

import os
import re
import stat
import shutil
import sqlite3
import zipfile
import tempfile
from contextlib import closing
from pathlib import Path
from typing import TextIO

from hoglint.ci.github import workflow_command
from hoglint.ledger.cache import FACTS
from hoglint.native.factdb import DATABASE_NAME

# SQLite replays a stale `-wal` into a new main file of the same name, so a database with either
# of these files present is never replaced.
SIDECAR_SUFFIXES = ("-wal", "-shm")
# The layout `stage` writes, relative to the uploaded directory.
ARCHIVE_DIRECTORY = f"{FACTS}/"
ARCHIVE_MEMBER = re.compile(rf"{FACTS}/({DATABASE_NAME.pattern})")
# A database for a large repo is a few hundred MB. The cap keeps an archive from filling the disk.
MAX_UNPACKED_BYTES = 4 * 1024**3


class FactCacheError(Exception):
    pass


def fact_databases(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(path for path in directory.iterdir() if path.is_file() and DATABASE_NAME.fullmatch(path.name))


def size_in_mb(path: Path) -> str:
    return f"{path.stat().st_size / 1024**2:.0f} MB"


def back_up(source: Path, target: Path) -> None:
    with closing(sqlite3.connect(source)) as reader, closing(sqlite3.connect(target)) as writer:
        reader.backup(writer)
        # One self-contained file. Hoglint sets WAL mode again each time it opens a database.
        writer.execute("PRAGMA journal_mode = DELETE")


def damage(database: Path) -> str | None:
    """What `PRAGMA quick_check` reports for `database`, or None when it reports nothing."""
    try:
        with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
            rows = connection.execute("PRAGMA quick_check").fetchall()
    except sqlite3.DatabaseError as error:
        return str(error)
    if rows == [("ok",)]:
        return None
    return "; ".join(str(row[0]) for row in rows[:5])


def database_name(member: zipfile.ZipInfo) -> str:
    match = ARCHIVE_MEMBER.fullmatch(member.filename)
    if match is None:
        raise FactCacheError(f"the archive holds {member.filename!r}, which is not a fact database")
    # Zips from tools that record no file mode carry 0 here.
    if stat.S_IFMT(member.external_attr >> 16) not in (0, stat.S_IFREG):
        raise FactCacheError(f"the archive member {member.filename} is not a regular file")
    return match.group(1)


class FactCache:
    """The fact databases of the cache root at `cache_root`, and a staging directory beside them.
    `warnings` collects the lines that say a database was not used."""

    def __init__(self, cache_root: Path, staging: Path) -> None:
        self.facts = cache_root / FACTS
        self.staged_facts = staging / FACTS
        self.warnings: list[str] = []
        self.kept: list[str] = []

    def keep(self, name: str) -> None:
        self.kept.append(f"{name} is already in {self.facts}, so the archive's copy is not used")

    def is_taken(self, name: str) -> bool:
        target = self.facts / name
        return target.exists() or any(Path(f"{target}{suffix}").exists() for suffix in SIDECAR_SUFFIXES)

    def stage(self) -> list[Path]:
        databases = fact_databases(self.facts)
        if not databases:
            raise FactCacheError(f"no fact database under {self.facts}")
        shutil.rmtree(self.staged_facts, ignore_errors=True)
        self.staged_facts.mkdir(parents=True)
        staged = []
        for database in databases:
            target = self.staged_facts / database.name
            back_up(database, target)
            staged.append(target)
        return staged

    def unpack(self, archive: Path, max_bytes: int = MAX_UNPACKED_BYTES) -> list[Path]:
        """Every member is checked before any is written, so a rejected archive stages nothing."""
        shutil.rmtree(self.staged_facts, ignore_errors=True)
        try:
            with zipfile.ZipFile(archive) as bundle:
                members = [member for member in bundle.infolist() if member.filename != ARCHIVE_DIRECTORY]
                names = [database_name(member) for member in members]
                if len(set(names)) != len(names):
                    raise FactCacheError("the archive holds a database name twice")
                if sum(member.file_size for member in members) > max_bytes:
                    raise FactCacheError(f"the archive unpacks to more than {max_bytes} bytes")
                self.staged_facts.mkdir(parents=True)
                for member, name in zip(members, names, strict=True):
                    # zipfile reads no more than the member's declared size and then checks its CRC,
                    # so a member cannot write past the cap checked above.
                    with bundle.open(member) as source, (self.staged_facts / name).open("xb") as target:
                        shutil.copyfileobj(source, target)
        except Exception:
            shutil.rmtree(self.staged_facts, ignore_errors=True)
            raise
        return fact_databases(self.staged_facts)

    def install_one(self, staged: Path) -> Path | None:
        # The staging directory can be on another filesystem than the root, so the copy is not
        # atomic. It goes to a temporary name next to the target, which Hoglint never opens, and
        # only a copy that passes quick_check is linked to the database name. Another process can
        # create the database while the copy is checked, and a rename would replace it under an
        # open writer; a link fails when the name exists, so the database that is there stays.
        self.facts.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(dir=self.facts, prefix=f".{staged.name}.", suffix=".partial")
        os.close(descriptor)
        partial = Path(name)
        try:
            shutil.copyfile(staged, partial)
            found = damage(partial)
            if found is not None:
                self.warnings.append(
                    f"The fact database {staged.name} is damaged ({found}), so Hoglint extracts every file again"
                )
                return None
            target = self.facts / staged.name
            os.link(partial, target)
            return target
        except FileExistsError:
            self.keep(staged.name)
            return None
        except OSError as error:
            self.warnings.append(f"Could not install {staged.name} ({error}), so Hoglint extracts every file again")
            return None
        finally:
            partial.unlink(missing_ok=True)

    def install(self) -> tuple[list[Path], list[str]]:
        """The databases installed, and the lines that name the ones the root already had."""
        installed = []
        for staged in fact_databases(self.staged_facts):
            if self.is_taken(staged.name):
                self.keep(staged.name)
                continue
            target = self.install_one(staged)
            if target is not None:
                installed.append(target)
        return installed, self.kept


class FactsCommand:
    """`stage` and `install`, with their lines. `--format github` turns a warning into a workflow
    warning, so the run's page shows it."""

    def __init__(self, cache: FactCache, out: TextIO, github: bool) -> None:
        self.cache = cache
        self.out = out
        self.github = github

    def say(self, line: str) -> None:
        self.out.write(line + "\n")

    def warn(self, line: str) -> None:
        # The line can hold an archive's text, such as a table name in a damaged database.
        self.say(workflow_command("warning", line) if self.github else f"warning: {line}")

    def stage(self) -> int:
        """1 when there is nothing to upload, so the workflow can skip the upload."""
        try:
            staged = self.cache.stage()
        except (FactCacheError, OSError, sqlite3.Error) as error:
            self.warn(f"{error}, so there is nothing to upload")
            return 1
        for path in staged:
            self.say(f"Staged {path.name} ({size_in_mb(path)})")
        return 0

    def install(self, archive: Path) -> int:
        """Always 0: a failed install costs a cold scan, never the run."""
        try:
            self.cache.unpack(archive)
        # Any failure, because the archive is untrusted input: zipfile also raises
        # NotImplementedError, RuntimeError, EOFError and zlib.error for a member it cannot read.
        except Exception as error:  # noqa: BLE001 - a bad archive costs a cold scan, never the step
            self.warn(f"The Hoglint fact archive is not used ({error}), so Hoglint starts cold")
            return 0
        installed, kept = self.cache.install()
        for line in kept:
            self.say(line)
        for line in self.cache.warnings:
            self.warn(line)
        if not installed:
            self.say("No fact database from the archive was installed, so Hoglint starts cold")
        for path in installed:
            self.say(f"Installed {path.name} ({size_in_mb(path)}) into {self.cache.facts}")
        return 0
