"""`hoglint ci facts`: stage the fact databases, and install an untrusted archive of them."""

from __future__ import annotations

import io
import os
import stat
import errno
import shutil
import sqlite3
import zipfile
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest

from hoglint.ci import facts
from hoglint.ci.facts import FactCache, FactCacheError, FactsCommand
from hoglint.cli import main

DATABASE = "bd7a09dcc21953c4-l6.sqlite"


def fill_fact_database(path: Path, rows: int) -> sqlite3.Connection:
    """A WAL database like Hoglint's, left open so its rows stay in the `-wal` file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA wal_autocheckpoint = 0")
    connection.execute("CREATE TABLE facts (id INTEGER PRIMARY KEY, body BLOB NOT NULL)")
    with connection:
        connection.executemany("INSERT INTO facts (body) VALUES (?)", [(bytes([n % 256]) * 2000,) for n in range(rows)])
    return connection


def row_count(path: Path) -> int:
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute("SELECT count(*) FROM facts").fetchone()[0]


def files_in(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir()) if directory.is_dir() else []


def staged_master(tmp_path: Path, rows: int = 200) -> Path:
    """The staging directory a master run uploads, with one database of `rows` rows."""
    staging = tmp_path / "staging"
    with closing(fill_fact_database(tmp_path / "master" / "facts" / DATABASE, rows=rows)):
        FactCache(tmp_path / "master", staging).stage()
    return staging


def member(name: str, *, mode: int = stat.S_IFREG | 0o644) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name)
    info.external_attr = mode << 16
    return info


class TestStageAndInstall:
    def test_a_store_reaches_a_fresh_root_with_the_rows_still_in_its_wal(self, tmp_path: Path) -> None:
        master_root, master_staging = tmp_path / "master", tmp_path / "master-staging"
        pr_root, pr_staging = tmp_path / "pr", tmp_path / "pr-staging"
        with closing(fill_fact_database(master_root / "facts" / DATABASE, rows=200)):
            (master_root / "facts" / f"{DATABASE}.corrupt-1700000000").write_bytes(b"moved aside")
            (master_root / "facts" / f"{DATABASE}.opened").touch()
            assert (master_root / "facts" / f"{DATABASE}-wal").stat().st_size > 0

            FactCache(master_root, master_staging).stage()

        assert files_in(master_staging / "facts") == [DATABASE]
        archive = Path(shutil.make_archive(str(tmp_path / "artifact"), "zip", root_dir=master_staging))
        pr_cache = FactCache(pr_root, pr_staging)
        pr_cache.unpack(archive)
        installed, kept = pr_cache.install()

        assert installed == [pr_root / "facts" / DATABASE]
        assert kept == []
        assert row_count(pr_root / "facts" / DATABASE) == 200

    def test_stage_with_no_database_raises(self, tmp_path: Path) -> None:
        with pytest.raises(FactCacheError):
            FactCache(tmp_path / "empty", tmp_path / "staging").stage()


class TestRefusals:
    @pytest.mark.parametrize(
        "members",
        [
            pytest.param([(member(f"../{DATABASE}"), b"facts")], id="parent directory"),
            pytest.param([(member(f"facts/../../{DATABASE}"), b"facts")], id="traversal inside facts"),
            pytest.param([(member("{outside}/" + DATABASE), b"facts")], id="absolute path"),
            pytest.param([(member(DATABASE), b"facts")], id="outside facts"),
            pytest.param(
                [(member(f"facts/{DATABASE}", mode=stat.S_IFLNK | 0o777), "{outside}/" + DATABASE)], id="symlink"
            ),
            pytest.param([(member("facts/sub", mode=stat.S_IFDIR | 0o755), b"")], id="directory member"),
            pytest.param(
                [(member(f"facts/{DATABASE}"), b"facts"), (member("scripts/run.py"), b"run me")],
                id="script next to a database",
            ),
            pytest.param([(member(f"facts/{DATABASE}-wal"), b"wal")], id="a wal file"),
            pytest.param(
                [(member(f"facts/{DATABASE}"), b"a"), (member(f"facts/{DATABASE}"), b"b")],
                id="twice",
                marks=pytest.mark.filterwarnings("ignore:Duplicate name"),
            ),
            pytest.param([(member(f"facts/{DATABASE}"), b"x" * 2048)], id="over the size cap"),
        ],
    )
    def test_an_archive_with_a_member_stage_never_writes_is_rejected_whole(
        self, tmp_path: Path, members: list[tuple[zipfile.ZipInfo, bytes | str]]
    ) -> None:
        outside = tmp_path / "outside"
        archive = tmp_path / "artifact.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            for info, data in members:
                info.filename = info.filename.replace("{outside}", str(outside))
                bundle.writestr(info, data.replace("{outside}", str(outside)) if isinstance(data, str) else data)
        cache = FactCache(tmp_path / "pr", tmp_path / "pr-staging")

        with pytest.raises(FactCacheError):
            cache.unpack(archive, max_bytes=1024)

        assert files_in(tmp_path / "pr-staging" / "facts") == []
        assert not outside.exists()
        assert sorted(path.name for path in tmp_path.iterdir()) == ["artifact.zip"]

    @pytest.mark.parametrize(
        "damage",
        [
            pytest.param(lambda data: data[: len(data) // 2], id="truncated"),
            pytest.param(lambda data: data[:4096] + b"\xff" * (len(data) - 4096), id="pages overwritten"),
            pytest.param(lambda data: b"not sqlite" * 100, id="not a database"),
        ],
    )
    def test_a_database_that_fails_quick_check_is_dropped_and_leaves_the_root_cold(
        self, tmp_path: Path, damage: Callable[[bytes], bytes]
    ) -> None:
        staging = staged_master(tmp_path)
        staged = staging / "facts" / DATABASE
        staged.write_bytes(damage(staged.read_bytes()))
        cache = FactCache(tmp_path / "pr", staging)

        installed, _ = cache.install()

        assert installed == []
        assert files_in(tmp_path / "pr" / "facts") == []
        assert len(cache.warnings) == 1
        assert cache.warnings[0].startswith(f"The fact database {DATABASE} is damaged")

    def test_a_copy_that_fails_half_way_leaves_no_live_database(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        staging = staged_master(tmp_path)

        def rename_across_filesystems(source: object, target: object) -> None:
            raise OSError(errno.EXDEV, "Invalid cross-device link")

        def copy_until_the_disk_is_full(source: Path, target: Path, *args: object, **kwargs: object) -> None:
            Path(target).write_bytes(Path(source).read_bytes()[:512])
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(os, "rename", rename_across_filesystems)
        monkeypatch.setattr(shutil, "copyfile", copy_until_the_disk_is_full)
        installed, _ = FactCache(tmp_path / "pr", staging).install()

        assert installed == []
        assert files_in(tmp_path / "pr" / "facts") == []

    @pytest.mark.parametrize("existing", [DATABASE, f"{DATABASE}-wal", f"{DATABASE}-shm"])
    def test_install_never_replaces_a_database_the_root_already_has(self, tmp_path: Path, existing: str) -> None:
        staging = staged_master(tmp_path, rows=10)
        (tmp_path / "pr" / "facts").mkdir(parents=True)
        (tmp_path / "pr" / "facts" / existing).write_bytes(b"the job's own")

        installed, kept = FactCache(tmp_path / "pr", staging).install()

        assert installed == []
        assert kept == [f"{DATABASE} is already in {tmp_path / 'pr' / 'facts'}, so the archive's copy is not used"]
        assert (tmp_path / "pr" / "facts" / existing).read_bytes() == b"the job's own"

    def test_install_never_replaces_a_database_another_process_creates_during_the_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        staging = staged_master(tmp_path, rows=10)
        target = tmp_path / "pr" / "facts" / DATABASE
        check = facts.damage

        def another_process_creates_the_database(database: Path) -> str | None:
            target.write_bytes(b"the job's own")
            return check(database)

        monkeypatch.setattr(facts, "damage", another_process_creates_the_database)
        installed, kept = FactCache(tmp_path / "pr", staging).install()

        assert installed == []
        assert kept == [f"{DATABASE} is already in {tmp_path / 'pr' / 'facts'}, so the archive's copy is not used"]
        assert target.read_bytes() == b"the job's own"
        assert files_in(tmp_path / "pr" / "facts") == [DATABASE]


class TestCommand:
    def test_a_rejected_archive_says_so_in_one_line_and_exits_0(self, tmp_path: Path) -> None:
        archive = tmp_path / "artifact.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr(member("../evil.sqlite"), b"x")
        out = io.StringIO()
        command = FactsCommand(FactCache(tmp_path / "root", tmp_path / "staging"), out, github=True)

        assert command.install(archive) == 0
        assert out.getvalue().splitlines() == [
            "::warning::The Hoglint fact archive is not used (the archive holds '../evil.sqlite', which is not a "
            "fact database), so Hoglint starts cold"
        ]

    def test_an_archive_s_text_in_a_warning_runs_no_workflow_command(self, tmp_path: Path) -> None:
        staging = tmp_path / "staging"
        staged = staging / "facts" / DATABASE
        staged.parent.mkdir(parents=True)
        with closing(sqlite3.connect(staged)) as connection:
            connection.execute('CREATE TABLE "t\n::error::forged" (x)')
            connection.execute("PRAGMA writable_schema = ON")
            connection.execute("UPDATE sqlite_master SET sql = 'CREATE TABLE broken('")
            connection.commit()
        out = io.StringIO()
        command = FactsCommand(FactCache(tmp_path / "root", staging), out, github=True)

        command.cache.install()
        for line in command.cache.warnings:
            command.warn(line)

        assert out.getvalue().splitlines() == [
            f"::warning::The fact database {DATABASE} is damaged (malformed database schema "
            "(t%0A::error::forged)), so Hoglint extracts every file again"
        ]

    def test_an_archive_that_is_no_zip_exits_0(self, tmp_path: Path) -> None:
        archive = tmp_path / "artifact.zip"
        archive.write_bytes(b"not a zip")
        out = io.StringIO()
        command = FactsCommand(FactCache(tmp_path / "root", tmp_path / "staging"), out, github=False)

        assert command.install(archive) == 0
        assert out.getvalue().startswith("warning: The Hoglint fact archive is not used (")

    def test_hoglint_ci_facts_stages_and_installs_through_the_cache_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        master_cache, pr_cache = tmp_path / "master-cache", tmp_path / "pr-cache"
        with closing(fill_fact_database(master_cache / "hoglint" / "facts" / DATABASE, rows=50)):
            monkeypatch.setenv("XDG_CACHE_HOME", str(master_cache))
            assert main(["ci", "facts", "stage", str(tmp_path / "upload")]) == 0
        archive = Path(shutil.make_archive(str(tmp_path / "artifact"), "zip", root_dir=tmp_path / "upload"))
        monkeypatch.setenv("XDG_CACHE_HOME", str(pr_cache))
        assert main(["ci", "facts", "install", str(archive), str(tmp_path / "pr-staging")]) == 0

        assert row_count(pr_cache / "hoglint" / "facts" / DATABASE) == 50
        out = capsys.readouterr().out.splitlines()
        assert out[0].startswith(f"Staged {DATABASE} (")
        assert out[1].startswith(f"Installed {DATABASE} (")

    def test_stage_with_no_database_exits_1(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
        assert main(["ci", "facts", "stage", str(tmp_path / "upload")]) == 1
        assert capsys.readouterr().out.startswith("::warning::no fact database under ")
