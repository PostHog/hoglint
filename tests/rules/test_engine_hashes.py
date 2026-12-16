"""Install a base pin from local wheels only, including a dependency brought in by an extra."""

from __future__ import annotations

import base64
import hashlib
import tarfile
import zipfile
import threading
import subprocess
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from unittest.mock import patch

from hoglint.cli import Commands, CompareBase
from hoglint.config import load_config
from hoglint.config.model import DEFAULT_INSTALL
from hoglint.engine_lock import constraints
from hoglint.ledger.errors import EngineError

from rules.test_compare import (
    FILES,
    RUNNING_VERSION,
    git_in,
    hoglint,
    installed_engine,
    lock_pinning,
    needs_extractor,
    write_files,
)


def wheel(directory: Path, name: str, requires: str, body: str) -> str:
    stem = f"{name}-1.0"
    path = directory / f"{stem}-py3-none-any.whl"
    info = f"{stem}.dist-info"
    files = {
        f"{info}/METADATA": f"Metadata-Version: 2.2\nName: {name}\nVersion: 1.0\n{requires}\n",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        f"{name}/__init__.py": "",
        f"{name}/__main__.py": body,
    }
    files[f"{info}/RECORD"] = "".join(f"{key},,\n" for key in [*files, f"{info}/RECORD"])
    with zipfile.ZipFile(path, "w") as archive:
        for key, text in files.items():
            archive.writestr(key, text)
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def wheels(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    directory = tmp_path / "local wheels"
    directory.mkdir()
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_NO_INDEX", "1")
    monkeypatch.setenv("UV_FIND_LINKS", directory.as_uri())
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv-cache"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    return {
        "hoglint": wheel(directory, "hoglint", "Requires-Dist: middle[speed]", "import leaf\nprint('local-id')"),
        "middle": wheel(directory, "middle", 'Provides-Extra: speed\nRequires-Dist: leaf; extra == "speed"', ""),
        "leaf": wheel(directory, "leaf", "", ""),
    }


def base_lock(hashes: dict[str, str]) -> str:
    lock = ""
    for name in ("hoglint", "middle", "leaf"):
        lock += f'[[package]]\nname = "{name}"\nversion = "1.0"\n'
        if name in hashes:
            lock += f'wheels = [{{hash = "{hashes[name]}"}}]\n'
        if name == "hoglint":
            lock += 'dependencies = [{name = "middle", extra = ["speed"]}]\n'
        if name == "middle":
            lock += '[package.optional-dependencies]\nspeed = [{name = "leaf"}]\n'
    return lock + '[[package]]\nname = "unrelated"\nversion = "2"\n'


def pin(root: Path, hashes: dict[str, str], install: str = "") -> Path:
    config = root / "hoglint.toml"
    config.write_text("schema = 1\n" + (f'[engine]\ninstall = "{install}"\n' if install else ""))
    (root / "uv.lock").write_text(base_lock(hashes))
    return install_pin(root)


def install_pin(root: Path) -> Path:
    commands = Commands(root, root)
    engine = commands.base_engines.pinned(root, load_config(root))
    assert engine is not None
    assert engine.id == "local-id"
    assert engine.cwd is not None
    return engine.cwd


@pytest.mark.parametrize("name", ["hoglint", "middle", "leaf"])
def test_tampered_wheel_is_refused(tmp_path: Path, wheels: dict[str, str], name: str) -> None:
    with zipfile.ZipFile(tmp_path / "local wheels" / f"{name}-1.0-py3-none-any.whl", "a") as archive:
        archive.comment = b"changed after locking"
    with pytest.raises(EngineError, match="did not install") as failed:
        pin(tmp_path, wheels)
    assert "hash" in str(failed.value).lower()
    assert name in str(failed.value)


@pytest.mark.parametrize("name", ["hoglint", "middle", "leaf"])
def test_partial_hashes_name_the_package(tmp_path: Path, wheels: dict[str, str], name: str) -> None:
    del wheels[name]
    with pytest.raises(EngineError, match=f"no hash for {name}"):
        pin(tmp_path, wheels)


def test_verified_install_depends_on_the_locked_requirements(tmp_path: Path, wheels: dict[str, str]) -> None:
    old = pin(tmp_path, {})
    verified = pin(tmp_path, wheels)
    assert verified != old
    assert pin(tmp_path, wheels) == verified
    wheels["leaf"] = "sha256:" + "0" * 64
    with pytest.raises(EngineError, match="did not install"):
        pin(tmp_path, wheels)


def test_matching_hashes_install(tmp_path: Path, wheels: dict[str, str]) -> None:
    assert (pin(tmp_path, wheels) / "leaf").is_dir()


def test_hashless_lock_uses_the_original_install(tmp_path: Path, wheels: dict[str, str]) -> None:
    assert pin(tmp_path, {}) == Commands(tmp_path, tmp_path).base_engines.installs.kept("1.0")


def test_explicit_install_owns_verification_even_when_spelled_like_the_default(
    tmp_path: Path, wheels: dict[str, str]
) -> None:
    del wheels["leaf"]
    assert (pin(tmp_path, wheels, DEFAULT_INSTALL) / "leaf").is_dir()


@needs_extractor
@pytest.mark.parametrize("partial", [False, True])
def test_compare_reports_an_untrusted_base_dependency(tmp_path: Path, wheels: dict[str, str], partial: bool) -> None:
    repo = tmp_path / "repo"
    site = installed_engine(tmp_path)
    write_files(repo, FILES)
    git_in(repo, "init", "-q")
    assert hoglint(repo, "check", "--write-ledger", "--record-growth", package_root=site).returncode == 0
    if partial:
        del wheels["leaf"]
    else:
        wheels["leaf"] = "sha256:" + "0" * 64
    (repo / "uv.lock").write_text(base_lock(wheels))
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    (repo / "uv.lock").write_text(lock_pinning(RUNNING_VERSION))
    git_in(repo, "commit", "-qam", "head")
    result = hoglint(repo, "compare", "--base", "HEAD^", package_root=site)
    assert result.returncode == 3, result.stdout + result.stderr
    assert "base engine could not run (not judged)" in result.stdout
    assert "leaf" in result.stdout
    assert "hash" in result.stdout.lower()


def test_hashes_include_all_archives_in_a_stable_order() -> None:
    first = "sha256:" + "1" * 64
    second = "sha256:" + "2" * 64
    third = "sha256:" + "3" * 64
    package = {
        "name": "hoglint",
        "version": "1.0",
        "wheels": [{"hash": third}, {"hash": first}],
        "sdist": {"hash": second},
    }
    pins, registries = constraints([package], "hoglint")
    assert registries == ()
    assert pins == f"hoglint==1.0 --hash={first} --hash={second} --hash={third}\n"


def test_invalid_hash_does_not_reach_the_installer(tmp_path: Path, wheels: dict[str, str]) -> None:
    wheels["middle"] = "sha256:invalid"
    with pytest.raises(EngineError, match="invalid hash for middle"):
        pin(tmp_path, wheels)


def test_source_only_dependency_cannot_run_a_build_backend(tmp_path: Path, wheels: dict[str, str]) -> None:
    directory = tmp_path / "local wheels"
    (directory / "leaf-1.0-py3-none-any.whl").unlink()
    source = tmp_path / "leaf-1.0"
    source.mkdir()
    marker = tmp_path / "backend-ran"
    (source / "pyproject.toml").write_text(
        '[build-system]\nrequires = []\nbuild-backend = "backend"\nbackend-path = ["."]\n'
    )
    (source / "backend.py").write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
    archive = directory / "leaf-1.0.tar.gz"
    with tarfile.open(archive, "w:gz") as out:
        out.add(source, arcname=source.name)
    digest = "sha256:" + hashlib.sha256(archive.read_bytes()).hexdigest()
    del wheels["leaf"]
    lock = base_lock(wheels).replace('name = "leaf"\n', f'name = "leaf"\nsdist = {{hash = "{digest}"}}\n')
    (tmp_path / "uv.lock").write_text(lock)
    (tmp_path / "hoglint.toml").write_text("schema = 1\n")
    with pytest.raises(EngineError, match="did not install") as failed:
        install_pin(tmp_path)
    assert "leaf" in str(failed.value)
    assert not marker.exists()


def test_wheel_cannot_add_a_dependency_absent_from_the_lock(tmp_path: Path, wheels: dict[str, str]) -> None:
    directory = tmp_path / "local wheels"
    wheel(directory, "unlisted", "", "")
    wheels["leaf"] = wheel(directory, "leaf", "Requires-Dist: unlisted", "")
    with pytest.raises(EngineError, match="did not install") as failed:
        pin(tmp_path, wheels)
    assert "unlisted" in str(failed.value)


def test_extra_must_be_a_list(tmp_path: Path, wheels: dict[str, str]) -> None:
    lock = base_lock(wheels).replace('extra = ["speed"]', 'extra = "speed"')
    (tmp_path / "uv.lock").write_text(lock)
    (tmp_path / "hoglint.toml").write_text("schema = 1\n")
    with pytest.raises(EngineError, match="invalid extra for middle"):
        install_pin(tmp_path)


@pytest.fixture
def registry(tmp_path: Path, wheels: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.delenv("UV_NO_CONFIG", raising=False)
    monkeypatch.delenv("UV_NO_INDEX")
    monkeypatch.delenv("UV_FIND_LINKS")
    index = tmp_path / "simple"
    for name in wheels:
        directory = index / name
        directory.mkdir(parents=True)
        path = next((tmp_path / "local wheels").glob(f"{name}-*.whl"))
        path.rename(directory / path.name)
        (directory / "index.html").write_text(
            f'<a href="{path.name}" data-upload-time="2026-01-01T00:00:00Z">{path.name}</a>'
        )
    return index.as_uri()


@pytest.mark.parametrize("setting", ['constraint-dependencies = ["unrelated<9"]', 'exclude-newer = "2000-01-01"'])
def test_project_settings_do_not_change_a_verified_install(
    tmp_path: Path, wheels: dict[str, str], registry: str, monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    monkeypatch.setenv("UV_DEFAULT_INDEX", registry)
    (tmp_path / "pyproject.toml").write_text(f"[tool.uv]\n{setting}\n")
    assert (pin(tmp_path, wheels) / "leaf").is_dir()


def test_verified_install_uses_the_locked_registry(tmp_path: Path, wheels: dict[str, str], registry: str) -> None:
    (tmp_path / "hoglint.toml").write_text("schema = 1\n")
    lock = base_lock(wheels).replace('version = "1.0"', f'version = "1.0"\nsource = {{registry = "{registry}"}}')
    (tmp_path / "uv.lock").write_text(lock)
    assert (install_pin(tmp_path) / "leaf").is_dir()


@pytest.mark.parametrize("install", ["", DEFAULT_INSTALL])
def test_unverified_installs_keep_project_settings(
    tmp_path: Path, wheels: dict[str, str], registry: str, monkeypatch: pytest.MonkeyPatch, install: str
) -> None:
    monkeypatch.setenv("UV_DEFAULT_INDEX", registry)
    (tmp_path / "pyproject.toml").write_text('[tool.uv]\nexclude-newer = "2000-01-01"\n')
    with pytest.raises(EngineError, match="exclude-newer"):
        pin(tmp_path, wheels if install else {}, install)


def test_verified_install_isolates_only_uv_resolution_settings(
    tmp_path: Path, wheels: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    removed = {"UV_CONFIG_FILE", "UV_EXCLUDE_NEWER", "UV_EXCLUDE_NEWER_PACKAGE", "UV_OVERRIDE"}
    kept = {"UV_NATIVE_TLS": "true", "UV_KEYRING_PROVIDER": "disabled", "UV_INDEX_LOCAL_USERNAME": "reader"}
    for key in removed:
        monkeypatch.setenv(key, "unused")
    for key, value in kept.items():
        monkeypatch.setenv(key, value)
    with patch("hoglint.cli.subprocess.run", wraps=subprocess.run) as run:
        assert (pin(tmp_path, wheels) / "leaf").is_dir()
    [env] = [call.kwargs["env"] for call in run.call_args_list if "--require-hashes" in call.args[0]]
    assert not removed.intersection(env)
    assert kept.items() <= env.items()


def test_locked_dependency_can_use_a_second_registry(tmp_path: Path, wheels: dict[str, str], registry: str) -> None:
    other = tmp_path / "second"
    other.mkdir()
    (tmp_path / "simple" / "leaf").rename(other / "leaf")
    (tmp_path / "hoglint.toml").write_text("schema = 1\n")
    lock = base_lock(wheels)
    for name in wheels:
        index = other.as_uri() if name == "leaf" else registry
        lock = lock.replace(f'name = "{name}"\n', f'name = "{name}"\nsource = {{registry = "{index}"}}\n')
    (tmp_path / "uv.lock").write_text(lock)
    assert (install_pin(tmp_path) / "leaf").is_dir()


@pytest.mark.usefixtures("registry")
@pytest.mark.parametrize("filename", ["pyproject.toml", "uv.toml"])
def test_locked_registry_uses_base_index_credentials(
    tmp_path: Path, wheels: dict[str, str], monkeypatch: pytest.MonkeyPatch, filename: str
) -> None:
    monkeypatch.delenv("UV_OFFLINE")
    monkeypatch.setenv("UV_INDEX_TEAM_WHEELS_USERNAME", "team")
    monkeypatch.setenv("UV_INDEX_TEAM_WHEELS_PASSWORD", "token")
    expected = "Basic " + base64.b64encode(b"team:token").decode()

    class PrivateIndex(SimpleHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.headers.get("Authorization") != expected:
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="wheels"')
                self.end_headers()
                return
            super().do_GET()

    handler = partial(PrivateIndex, directory=tmp_path)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        url = f"http://127.0.0.1:{server.server_port}/simple"
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "hoglint.toml").write_text("schema = 1\n")
        lock = base_lock(wheels)
        engine_url = url
        if filename == "uv.toml":
            # Make the private index secondary and give uv.toml precedence over pyproject.toml.
            public = tmp_path / "public"
            public.mkdir()
            (tmp_path / "simple" / "hoglint").rename(public / "hoglint")
            (repo / "pyproject.toml").write_text(f'[[tool.uv.index]]\nname = "other"\nurl = "{url}"\n')
            engine_url = public.as_uri()
        for name in wheels:
            index = engine_url if name == "hoglint" else url
            lock = lock.replace(f'name = "{name}"\n', f'name = "{name}"\nsource = {{registry = "{index}"}}\n')
        (repo / "uv.lock").write_text(lock)
        prefix = "tool.uv." if filename == "pyproject.toml" else ""
        (repo / filename).write_text(f'[[{prefix}index]]\nname = "team-wheels"\nurl = "{url}/"\n')
        git_in(repo, "init", "-q")
        git_in(repo, "add", "-A")
        git_in(repo, "commit", "-qm", "base")
        (repo / filename).unlink()
        commands = Commands(repo, tmp_path)
        base = CompareBase(commands.snapshots, "HEAD", commands.snapshots.tree_of("HEAD"))
        assert base.config is not None
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            engine = commands.base_engines.pinned(base.policy, base.config)
            assert engine is not None
            assert engine.id == "local-id"
        finally:
            server.shutdown()
            thread.join()
