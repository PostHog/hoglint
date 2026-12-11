"""The project's Python (hoglint/project_python.py): a run reads the analyzed project's environment,
not the one Hoglint runs in."""

from __future__ import annotations

import os
import sys
import json
import importlib
import sysconfig
import subprocess
from pathlib import Path

import pytest

from hoglint.cli import BaseEngines, EngineInstalls
from hoglint.config.model import DEFAULT_INSTALL
from hoglint.ledger.envelope import Framework
from hoglint.ledger.errors import ConfigError, EngineError
from hoglint.project_python import PROJECT_PYTHON_ENV, RUNNING, ProjectLookup, ProjectPython, environment_of
from stub_site import stub_site_lookup

from rules.test_compare import (
    CONFIG,
    FILES,
    RUNNING_VERSION,
    engine_calls,
    git_in,
    hoglint,
    installed_engine,
    lock_pinning,
    needs_extractor,
    stub_install,
    write_files,
)

# The external package the project's environment holds and Hoglint's own does not.
EXTERNAL = "hoglint_probe_external"
EXTERNAL_FILES = {
    f"{EXTERNAL}/__init__.py": "from hoglint_probe_external.core import charge\n",
    f"{EXTERNAL}/core.py": "def charge():\n    return 1\n",
}
CONFIG_WITH_EXTERNAL = CONFIG.replace("[discovery]\n", f'[discovery]\nexternal = ["{EXTERNAL}"]\n', 1)
MISSING = "config:missing-external"


def project_environment(root: Path, packages: dict[str, str]) -> Path:
    """A virtual environment at `root` that holds `packages` (path inside site-packages -> text),
    and reaches this interpreter's site-packages through a `.pth` line, so Hoglint's dependencies
    import there too and Hoglint can also run inside it. Returns its interpreter."""
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(root)], check=True)
    python = root / "bin" / "python"
    asked = [str(python), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"]
    purelib = Path(subprocess.run(asked, check=True, capture_output=True, text=True).stdout.strip())
    write_files(purelib, packages)
    # `addsitedir`, not a path line: the directory's own `.pth` files must run too.
    own = sysconfig.get_paths()["purelib"]
    (purelib / "hoglint-dependencies.pth").write_text(f"import site; site.addsitedir({own!r})\n")
    return python


def without_environment() -> dict[str, str]:
    """No inherited `VIRTUAL_ENV` or handed-on project Python: the test sets the lookup itself."""
    return {"VIRTUAL_ENV": "", PROJECT_PYTHON_ENV: ""}


def run_json(repo: Path, python: Path | None = None, env: dict[str, str] | None = None) -> tuple[int, dict]:
    """`check --json` by Hoglint under `python` (default: this interpreter)."""
    if python is None:
        done = hoglint(repo, "check", "--json", env={**without_environment(), **(env or {})})
    else:
        done = hoglint_under(python, repo, "check", "--json", env={**without_environment(), **(env or {})})
    assert done.stdout, done.stderr
    return done.returncode, json.loads(done.stdout)


def hoglint_under(python: Path, repo: Path, *args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """`hoglint` from this checkout, run by another interpreter."""
    root = Path(__file__).resolve().parents[2]
    cache = repo.parent / f"{repo.name}-cache"
    full_env = {**os.environ, "PYTHONPATH": str(root), "XDG_CACHE_HOME": str(cache), **env}
    command = [str(python), "-m", "hoglint", "--repo", str(repo), *args]
    return subprocess.run(command, capture_output=True, text=True, env=full_env, cwd=repo.parent, check=False)


def comparable(result: dict) -> dict:
    """The result without what differs between two runs of the same tree."""
    return {key: value for key, value in result.items() if key not in {"timings", "elapsed", "cache"}}


def tiny_repo(root: Path, config: str = CONFIG_WITH_EXTERNAL) -> Path:
    repo = root / "repo"
    files = {**FILES, "hoglint.toml": config, ".gitignore": ".venv/\nproject-env/\n"}
    files["core/api.py"] = f"from products.billing.facade import charge\nfrom {EXTERNAL} import charge as paid\n"
    write_files(repo, files)
    git_in(repo, "init", "-q")
    return repo


def write_ledger(repo: Path, python: Path) -> None:
    """The tree's debt, recorded inside the project environment, so a clean run exits 0."""
    done = hoglint_under(python, repo, "check", "--write-ledger", "--record-growth", env=without_environment())
    assert done.returncode == 0, done.stdout + done.stderr


def items_of(result: dict, rule: str) -> list[dict]:
    unknowns = result["unknowns"] + result["advisory_unknowns"]
    return [item for item in unknowns if item["rule"] == rule]


@needs_extractor
def test_a_run_outside_the_project_environment_reads_it_as_a_run_inside_does(tmp_path: Path) -> None:
    repo = tiny_repo(tmp_path)
    python = project_environment(repo / ".venv", EXTERNAL_FILES)
    write_ledger(repo, python)

    inside = run_json(repo, python)
    outside = run_json(repo)
    assert not items_of(inside[1], MISSING), inside
    assert comparable(outside[1]) == comparable(inside[1])
    assert outside[0] == inside[0] == 0

    # With no project environment to find, the run reads none of the package's sources, and says
    # so, as a run in an interpreter without the package always did.
    (repo / ".venv").rename(tmp_path / "elsewhere")
    _, alone = run_json(repo)
    [item] = items_of(alone, MISSING)
    assert item["key"] == EXTERNAL
    assert f"the project's Python (the interpreter hoglint runs in, {sys.executable})" in item["reason"]


@needs_extractor
def test_discovery_python_names_the_project_interpreter(tmp_path: Path) -> None:
    config = CONFIG_WITH_EXTERNAL.replace("[discovery]\n", '[discovery]\npython = "project-env/bin/python"\n', 1)
    repo = tiny_repo(tmp_path, config)
    python = project_environment(repo / "project-env", EXTERNAL_FILES)
    write_ledger(repo, python)
    inside = run_json(repo, python)
    outside = run_json(repo)
    assert not items_of(outside[1], MISSING), outside
    assert comparable(outside[1]) == comparable(inside[1])

    # A configured interpreter that does not exist is a config error, never a run that reads nothing.
    (repo / "hoglint.toml").write_text(config.replace("project-env/bin/python", "no-env/bin/python"))
    done = hoglint(repo, "check", env=without_environment())
    assert done.returncode == 2, done.stdout + done.stderr
    assert "discovery.python: no-env/bin/python is no interpreter" in done.stderr


def fake_environment(root: Path) -> Path:
    """A directory that looks like a virtual environment to the lookup: `bin/python` and `pyvenv.cfg`."""
    write_files(root, {"bin/python": "", "pyvenv.cfg": "home = /nowhere\n"})
    return root / "bin" / "python"


def test_the_lookup_order(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    passed = fake_environment(tmp_path / "passed")
    active = fake_environment(tmp_path / "active")
    project = fake_environment(tmp_path / "project")
    in_repo = fake_environment(repo / ".venv")

    def found(environ: dict[str, str], configured: str | None = None) -> Path:
        lookup = ProjectLookup(repo, environ)
        lookup.configure(configured)
        return lookup.found.executable

    # The engine that started this one hands its project's Python on, ahead of everything.
    assert found({PROJECT_PYTHON_ENV: str(passed), "VIRTUAL_ENV": str(active.parents[1])}, "x") == passed
    assert found({"VIRTUAL_ENV": str(active.parents[1])}, "../project/bin/python") == project
    assert found({"VIRTUAL_ENV": str(active.parents[1])}) == active
    # An environment with no interpreter is passed over.
    assert found({"VIRTUAL_ENV": str(tmp_path / "gone")}) == in_repo
    (repo / ".venv" / "bin" / "python").unlink()
    fallback = ProjectLookup(repo, {}).found
    assert fallback.own
    assert fallback.origin == RUNNING


@pytest.mark.parametrize("configured", ["missing/bin/python", "", 3])
def test_a_bad_discovery_python_is_a_config_error(tmp_path: Path, configured: object) -> None:
    lookup = ProjectLookup(tmp_path, {})
    lookup.configure(configured)
    with pytest.raises(ConfigError, match=r"discovery\.python"):
        _ = lookup.found


def test_a_config_named_after_the_lookup_ran_is_an_engine_error(tmp_path: Path) -> None:
    lookup = ProjectLookup(tmp_path, {})
    assert lookup.found.own
    lookup.configure(None)
    with pytest.raises(EngineError, match="looked up before"):
        lookup.configure("env/bin/python")


def test_the_running_interpreter_is_asked_nothing(tmp_path: Path) -> None:
    """When the project's Python is the one Hoglint runs in, the answer comes from this process."""
    own = ProjectPython(Path(sys.executable), "test")
    assert own.own
    assert environment_of(Path(sys.executable)) == environment_of(Path(sys.prefix) / "bin" / "python")
    assert own.purelib == Path(sysconfig.get_paths()["purelib"])
    broken = ProjectPython(tmp_path / "no-python", "test")
    assert not broken.own


def test_project_distributions_import_after_hoglint_own(tmp_path: Path) -> None:
    """A provider's distribution imports from the project's environment; Hoglint's own
    dependencies keep precedence over the project's copies."""
    shadow = "meteorjson"
    python = project_environment(
        tmp_path / "env", {"probe_provider_dist/__init__.py": "VALUE = 1\n", f"{shadow}/__init__.py": "SHADOW = 1\n"}
    )
    project = ProjectPython(python, "test")
    assert not project.own
    before = list(sys.path)
    try:
        project.make_importable()
        assert importlib.import_module("probe_provider_dist").VALUE == 1
        own = importlib.import_module(shadow)
        assert not hasattr(own, "SHADOW")
        assert sys.path[: len(before)] == before
    finally:
        sys.path[:] = before
        sys.modules.pop("probe_provider_dist", None)


@needs_extractor
def test_a_pinned_base_engine_installs_and_runs_under_the_project_python(tmp_path: Path) -> None:
    """An engine older than the project's Python reads its own interpreter's site-packages, so a
    base engine runs under the project's Python, never under the one the head engine runs in."""
    repo = tmp_path / "repo"
    site = installed_engine(tmp_path)
    install = stub_install(tmp_path, site, silent=False)
    config = CONFIG + f"\n[engine]\ninstall = '{install}'\n"
    write_files(repo, {**FILES, ".gitignore": ".venv/\n", "uv.lock": lock_pinning(None), "hoglint.toml": config})
    python = project_environment(repo / ".venv", {})
    git_in(repo, "init", "-q")
    env = without_environment()
    assert hoglint(repo, "check", "--write-ledger", "--record-growth", package_root=site, env=env).returncode == 0
    (repo / "uv.lock").write_text(lock_pinning("0.1.0"))
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    git_in(repo, "branch", "base")
    (repo / "uv.lock").write_text(lock_pinning(RUNNING_VERSION))
    (repo / "core" / "api.py").write_text("from products.billing.logic import charge\n")
    assert hoglint(repo, "check", "--write-ledger", "--record-growth", package_root=site, env=env).returncode == 0
    git_in(repo, "commit", "-qam", "head")

    compared = hoglint(repo, "compare", "--base", "base", package_root=site, env=env)
    assert compared.returncode == 1, compared.stdout + compared.stderr
    assert "code growth (fails) (1)" in compared.stdout
    calls = engine_calls(tmp_path / "engine.log")
    assert ["scan" if "scan" in call else call[0] for call in calls] == ["install", "engine-id", "scan", "scan"]
    assert {call[-1] for call in calls[1:]} == {str(python)}
    assert EngineInstalls.command(DEFAULT_INSTALL, "0.1.0", tmp_path)[5] == sys.executable
    lookup = ProjectLookup(repo, {"VIRTUAL_ENV": str(python.parents[1])})
    with lookup.as_current():
        assert EngineInstalls.command(DEFAULT_INSTALL, "0.1.0", tmp_path)[5] == str(python)
        assert BaseEngines.installed_engine(tmp_path).command == (str(python), "-m", "hoglint")


def test_the_running_version_is_read_next_to_the_running_package(tmp_path: Path) -> None:
    """A Hoglint the project's environment holds, even one ahead on `sys.path`, is never taken for
    the one running, so `LockPin.refuse_another` compares the pin with the engine that runs."""
    site = installed_engine(tmp_path)
    stale = tmp_path / "project-site"
    metadata = "Metadata-Version: 2.1\nName: hoglint\nVersion: 9.9.9\n"
    write_files(stale, {"hoglint-9.9.9.dist-info/METADATA": metadata})
    code = "from hoglint.cli import LockPin; print(LockPin.running())"
    env = {**os.environ, "PYTHONPATH": f"{stale}{os.pathsep}{site}"}
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, cwd=tmp_path, check=True
    )
    assert done.stdout.strip() == RUNNING_VERSION


# The framework part of a summary key as every published engine computes it, for the site below.
# A base engine pinned to an older version stores its summary under its own formula, and the head
# looks it up under its own (`Commands.base_key`), so the formula must never change: a change
# makes every warm and push across a pin change miss the stored base and scan it in full.
FRAMEWORK_OF_PROBE_SITE = "06b258e1f0e9290d"


def test_the_framework_key_part_is_the_one_older_engines_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    site = tmp_path / "site"
    record = "probe_framework/__init__.py,sha256=abc,10\nprobe_framework/core.py,sha256=def,20\n"
    write_files(site, {"probe_framework-1.2.dist-info/RECORD": record, "probe_framework/__init__.py": ""})
    monkeypatch.setattr(ProjectLookup, "running", stub_site_lookup(site))
    assert Framework.digest(("probe_framework", "probe_missing")) == FRAMEWORK_OF_PROBE_SITE


@needs_extractor
def test_a_base_engine_on_a_base_checkout_keeps_the_project_python(tmp_path: Path) -> None:
    """A base engine runs on a base checkout: a temp tree with no environment of its own, where
    a relative `[discovery] python` names a file that is not there. The engine that starts it
    hands it the project's Python, so the base scan reads the head's environment."""
    repo = tmp_path / "repo"
    site = installed_engine(tmp_path)
    install = stub_install(tmp_path, site, silent=False)
    config = CONFIG_WITH_EXTERNAL.replace("[discovery]\n", '[discovery]\npython = "project-env/bin/python"\n', 1)
    config += f"\n[engine]\ninstall = '{install}'\n"
    files = {**FILES, ".gitignore": "project-env/\n", "uv.lock": lock_pinning(None), "hoglint.toml": config}
    write_files(repo, files)
    python = project_environment(repo / "project-env", EXTERNAL_FILES)
    git_in(repo, "init", "-q")
    env = without_environment()
    assert hoglint(repo, "check", "--write-ledger", "--record-growth", package_root=site, env=env).returncode == 0
    (repo / "uv.lock").write_text(lock_pinning("0.1.0"))
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    git_in(repo, "branch", "base")
    (repo / "uv.lock").write_text(lock_pinning(RUNNING_VERSION))
    (repo / "core" / "api.py").write_text("from products.billing.logic import charge\n")
    assert hoglint(repo, "check", "--write-ledger", "--record-growth", package_root=site, env=env).returncode == 0
    git_in(repo, "commit", "-qam", "head")

    compared = hoglint(repo, "compare", "--base", "base", package_root=site, env=env)
    assert compared.returncode == 1, compared.stdout + compared.stderr
    assert "code growth (fails) (1)" in compared.stdout
    assert {call[-1] for call in engine_calls(tmp_path / "engine.log")[1:]} == {str(python)}
