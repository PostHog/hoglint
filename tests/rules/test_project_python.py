"""The project's Python (hoglint/project_python.py): a run reads the analyzed project's environment,
not the one Hoglint runs in."""

from __future__ import annotations

import os
import sys
import json
import shutil
import importlib
import sysconfig
import subprocess
from pathlib import Path

import pytest

from hoglint.cli import RUN_INSTALLED, BaseEngines, EngineInstalls
from hoglint.config.model import DEFAULT_INSTALL
from hoglint.ledger.envelope import Envelope, Framework
from hoglint.ledger.errors import ConfigError, EngineError
from hoglint.ledger.listing import WorktreeStatus
from hoglint.ledger.scan import ScanSummary
from hoglint.ledger.store import SummaryStore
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


def project_environment(root: Path, packages: dict[str, str], with_hoglint: bool = False) -> Path:
    """A virtual environment at `root` that holds `packages` (path inside site-packages -> text).
    `with_hoglint` lends it this interpreter's site-packages through a `.pth` line, so Hoglint's
    dependencies import there too and Hoglint can run inside it; without it, the environment
    holds none of them, as a project's need not. Returns its interpreter."""
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(root)], check=True)
    python = root / "bin" / "python"
    asked = [str(python), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"]
    purelib = Path(subprocess.run(asked, check=True, capture_output=True, text=True).stdout.strip())
    write_files(purelib, packages)
    if with_hoglint:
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
    python = project_environment(repo / ".venv", EXTERNAL_FILES, with_hoglint=True)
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
    python = project_environment(repo / "project-env", EXTERNAL_FILES, with_hoglint=True)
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


def found_in(repo: Path, environ: dict[str, str], configured: str | None = None) -> Path:
    lookup = ProjectLookup(repo, environ)
    lookup.configure(configured)
    return lookup.found.executable


def test_the_lookup_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git_in(repo, "init", "-q")
    passed = fake_environment(tmp_path / "passed")
    active = fake_environment(tmp_path / "active")
    project = fake_environment(tmp_path / "project")
    in_repo = fake_environment(repo / ".venv")

    # The engine that started this one hands its project's Python on, ahead of everything.
    assert found_in(repo, {PROJECT_PYTHON_ENV: str(passed), "VIRTUAL_ENV": str(active.parents[1])}, "x") == passed
    assert found_in(repo, {"VIRTUAL_ENV": str(active.parents[1])}, "../project/bin/python") == project
    assert found_in(repo, {"VIRTUAL_ENV": str(active.parents[1])}) == active
    assert found_in(repo, {"VIRTUAL_ENV": ""}) == in_repo
    # A VIRTUAL_ENV that names the repo's own untracked `.venv` takes it.
    assert found_in(repo, {"VIRTUAL_ENV": str(repo / ".venv")}) == in_repo
    # A relative VIRTUAL_ENV is made absolute from the working directory, so a base engine that
    # runs elsewhere gets the same interpreter.
    monkeypatch.chdir(tmp_path)
    assert found_in(repo, {"VIRTUAL_ENV": "active"}) == active
    # A directory that is no virtual environment is passed over.
    (repo / ".venv" / "bin" / "python").unlink()
    (repo / ".venv" / "pyvenv.cfg").unlink()
    fallback = ProjectLookup(repo, {}).found
    assert fallback.own
    assert fallback.origin == RUNNING


def test_an_environment_without_its_interpreter_is_an_engine_error(tmp_path: Path) -> None:
    """A set VIRTUAL_ENV, or a `.venv` with `pyvenv.cfg`, whose interpreter is gone (a Python
    upgrade leaves a dangling link) is an error, never a run that reads another environment."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git_in(repo, "init", "-q")
    fake_environment(repo / ".venv")
    with pytest.raises(EngineError, match=r"VIRTUAL_ENV names .*gone, but .* is missing or a dangling link"):
        found_in(repo, {"VIRTUAL_ENV": str(tmp_path / "gone")})
    dangling = fake_environment(tmp_path / "dangling")
    dangling.unlink()
    dangling.symlink_to(tmp_path / "removed-python")
    with pytest.raises(EngineError, match="dangling link"):
        found_in(repo, {"VIRTUAL_ENV": str(dangling.parents[1])})
    (repo / ".venv" / "bin" / "python").unlink()
    with pytest.raises(EngineError, match=r"\.venv is a virtual environment, but .*missing or a dangling link"):
        found_in(repo, {})


def interpreter_tree(root: Path, ran: Path) -> None:
    """A virtual environment at `root` whose `bin/python` leaves `ran` behind when it runs."""
    write_files(
        root, {"pyvenv.cfg": "home = /usr/bin\n", "bin/python": f'#!/bin/sh\ntouch {ran}\nexec {sys.executable} "$@"\n'}
    )
    (root / "bin" / "python").chmod(0o755)


def lookup_in(repo: Path, environ: dict[str, str] | None = None) -> ProjectPython:
    """The lookup's answer, asked for a version as a run asks, so a taken interpreter runs."""
    try:
        found = ProjectLookup(repo, environ or {}).found
        found.version()
        return found
    finally:
        WorktreeStatus.taken.clear()


@pytest.mark.parametrize(
    ("form", "says"),
    [
        # a file under it, committed with `git add -f`
        ("tracked-files", "is tracked by git"),
        # the entry itself, a link git tracks to a tracked directory that holds a venv
        ("tracked-link", "is tracked by git"),
        # a link git does not track, to a directory in the repo
        ("link-into-repo", "links into the repo's own tree"),
        # a submodule, whose files the index lists as one gitlink
        ("submodule", "is tracked by git"),
    ],
)
def test_a_venv_the_tree_supplies_is_never_run(tmp_path: Path, form: str, says: str) -> None:
    """A `.venv` the repo's tree supplies runs nothing: a clone would run what a commit put there.
    The run reads Hoglint's own environment and says why in the missing-external message."""
    repo = tiny_repo(tmp_path)
    ran = tmp_path / "ran"
    if form == "tracked-files":
        interpreter_tree(repo / ".venv", ran)
        git_in(repo, "add", "-f", ".venv/bin/python")
    elif form == "submodule":
        source = tmp_path / "venv-source"
        interpreter_tree(source, ran)
        git_in(source, "init", "-q")
        git_in(source, "add", "-A")
        git_in(source, "commit", "-qm", "an interpreter")
        git_in(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", "-f", str(source), ".venv")
    else:
        interpreter_tree(repo / "tools" / "env", ran)
        git_in(repo, "add", "tools")
        (repo / ".venv").symlink_to("tools/env")
        if form == "tracked-link":
            git_in(repo, "add", "-f", ".venv")
    found = lookup_in(repo)
    assert found.own
    assert f"{repo / '.venv'} {says}, so hoglint does not run it" in found.describe()
    # A caller's VIRTUAL_ENV that names it is refused the same way, and loudly: a set VIRTUAL_ENV
    # never falls through to another interpreter.
    with pytest.raises(EngineError, match=f"VIRTUAL_ENV names .*{says}, so hoglint does not run it"):
        lookup_in(repo, {"VIRTUAL_ENV": str(repo / ".venv")})
    assert not ran.exists()


def test_an_untracked_link_to_an_outside_venv_is_taken(tmp_path: Path) -> None:
    """A `.venv` link to an environment outside the repo is the developer's own choice."""
    repo = tiny_repo(tmp_path)
    ran = tmp_path / "ran"
    interpreter_tree(tmp_path / "outside-env", ran)
    (repo / ".venv").symlink_to(tmp_path / "outside-env")
    found = lookup_in(repo)
    assert found.executable == repo / ".venv" / "bin" / "python"
    assert not found.own
    assert ran.exists()


@needs_extractor
def test_a_check_says_why_it_ran_no_tracked_venv(tmp_path: Path) -> None:
    repo = tiny_repo(tmp_path)
    ran = tmp_path / "ran"
    write_files(repo, {".venv/bin/python": f'#!/bin/sh\ntouch {ran}\nexec {sys.executable} "$@"\n'})
    (repo / ".venv" / "bin" / "python").chmod(0o755)
    git_in(repo, "add", "-A")
    git_in(repo, "add", "-f", ".venv/bin/python")
    git_in(repo, "commit", "-qm", "a tree that holds an interpreter")
    _, result = run_json(repo)
    [item] = items_of(result, MISSING)
    # The summary names paths in the repo relative to it.
    assert "; .venv is tracked by git, so hoglint does not run it) has no hoglint_probe_external" in item["reason"]
    assert not ran.exists()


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


def test_the_answer_ignores_what_the_project_python_prints(tmp_path: Path) -> None:
    """A wrapper that prints a banner, or a `.pth` file that prints, never spoils the answer."""
    wrapper = tmp_path / "bin" / "python"
    write_files(wrapper.parent, {"python": f"#!/bin/sh\necho 'welcome to the project'\nexec {sys.executable} \"$@\"\n"})
    wrapper.chmod(0o755)
    project = ProjectPython(wrapper, "test")
    assert not project.own
    purelib = Path(sysconfig.get_paths()["purelib"])
    assert project.purelib == purelib
    assert project.package_locations(("yaml",)) == {"yaml": [str(purelib / "yaml")]}


def test_the_running_interpreter_is_asked_nothing(tmp_path: Path) -> None:
    """When the project's Python is the one Hoglint runs in, the answer comes from this process."""
    own = ProjectPython(Path(sys.executable), "test")
    assert own.own
    assert environment_of(Path(sys.executable)) == environment_of(Path(sys.prefix) / "bin" / "python")
    assert own.purelib == Path(sysconfig.get_paths()["purelib"])
    broken = ProjectPython(tmp_path / "no-python", "test")
    assert not broken.own


def test_project_distributions_import_after_hoglint_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A provider's distribution imports from the project's environment, even when Hoglint's own
    environment holds it too: the summary key hashes the project's copy. Hoglint's own
    dependencies keep precedence over the project's copies."""
    shadow = "meteorjson"
    both = "probe_provider_both"
    python = project_environment(
        tmp_path / "env",
        {
            "probe_provider_dist/__init__.py": "VALUE = 1\n",
            f"{both}/__init__.py": "COPY = 'project'\n",
            f"{shadow}/__init__.py": "SHADOW = 1\n",
        },
    )
    write_files(tmp_path / "hoglint-site", {f"{both}/__init__.py": "COPY = 'hoglint'\n"})
    monkeypatch.syspath_prepend(str(tmp_path / "hoglint-site"))
    project = ProjectPython(python, "test")
    assert not project.own
    before = list(sys.path)
    try:
        project.make_importable(("probe_provider_dist", both))
        assert importlib.import_module("probe_provider_dist").VALUE == 1
        assert importlib.import_module(both).COPY == "project"
        own = importlib.import_module(shadow)
        assert not hasattr(own, "SHADOW")
        assert sys.path[: len(before)] == before
    finally:
        sys.path[:] = before
        sys.modules.pop("probe_provider_dist", None)
        sys.modules.pop(both, None)


def pinned_base(tmp_path: Path, install: str, config: str, environment: str, packages: dict[str, str]) -> Path:
    """A repo whose base commit pins engine 0.1.0, installed by `install`, and whose head pins the
    running engine (`installed_engine(tmp_path)`) and grows one coupling. The project's
    environment sits at `environment` in the repo and holds `packages` and none of Hoglint's
    dependencies. Returns the repo."""
    repo = tmp_path / "repo"
    site = tmp_path / "site"
    config += f"\n[engine]\ninstall = '{install}'\n"
    ignored = f"{environment}/\n"
    write_files(repo, {**FILES, ".gitignore": ignored, "uv.lock": lock_pinning(None), "hoglint.toml": config})
    project_environment(repo / environment, packages)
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
    return repo


PEP_660_FINDER = """
import sys
from importlib.machinery import PathFinder


class Finder:
    @classmethod
    def find_spec(cls, name, path=None, target=None):
        return PathFinder.find_spec(name, [{source!r}]) if name == "probe_editable" else None


def install():
    sys.meta_path.append(Finder)
"""


def test_a_provider_distribution_an_editable_finder_installs_imports(tmp_path: Path) -> None:
    """An editable install through a meta-path finder (PEP 660: a `.pth` that runs code) puts no
    entry on the project's `sys.path`; the declared distribution is found where the project's own
    import system finds it."""
    source = tmp_path / "src"
    write_files(source, {"probe_editable/__init__.py": "COPY = 'editable'\n"})
    python = project_environment(
        tmp_path / "env",
        {
            "__editable___probe_finder.py": PEP_660_FINDER.format(source=str(source)),
            "__editable__.probe.pth": "import __editable___probe_finder; __editable___probe_finder.install()\n",
        },
    )
    project = ProjectPython(python, "test")
    before = list(sys.path)
    try:
        project.make_importable(("probe_editable",))
        assert importlib.import_module("probe_editable").COPY == "editable"
    finally:
        sys.path[:] = before
        sys.modules.pop("probe_editable", None)


@needs_extractor
def test_a_pinned_base_engine_installs_and_runs_under_the_project_python(tmp_path: Path) -> None:
    """An engine reads its own interpreter's site-packages, so a base engine runs under the
    project's Python, never under the one the head engine runs in. It takes its dependencies from
    its install, `.pth` files too, as the project's environment need not hold them."""
    site = installed_engine(tmp_path)
    install = stub_install(tmp_path, site, silent=False, with_dependencies=True)
    repo = pinned_base(tmp_path, install, CONFIG, ".venv", {})
    python = repo / ".venv" / "bin" / "python"

    compared = hoglint(repo, "compare", "--base", "base", package_root=site, env=without_environment())
    assert compared.returncode == 1, compared.stdout + compared.stderr
    assert "code growth (fails) (1)" in compared.stdout
    calls = engine_calls(tmp_path / "engine.log")
    assert ["scan" if "scan" in call else call[0] for call in calls] == ["install", "engine-id", "scan", "scan"]
    assert {call[-1] for call in calls[1:]} == {str(python)}
    assert EngineInstalls.command(DEFAULT_INSTALL, "0.1.0", tmp_path)[4] == sys.executable
    lookup = ProjectLookup(repo, {"VIRTUAL_ENV": str(python.parents[1])})
    with lookup.as_current():
        assert EngineInstalls.command(DEFAULT_INSTALL, "0.1.0", tmp_path)[4] == str(python)
        assert BaseEngines.installed_engine(tmp_path).command == (str(python), "-c", RUN_INSTALLED, str(tmp_path))


def test_a_base_engine_install_holds_its_dependencies_for_one_python(tmp_path: Path) -> None:
    """The default install brings the engine's dependencies, whose compiled parts fit one Python
    version, so an install is kept per version of the project's Python, under a name an older
    install without them never had."""
    assert "--no-deps" not in DEFAULT_INSTALL.split()
    installs = EngineInstalls(tmp_path, tmp_path, tmp_path / "engines")
    version = ".".join(map(str, sys.version_info[:2]))
    assert installs.kept("0.1.0") == tmp_path / "engines" / f"0.1.0-py{version}"
    target = tmp_path / "target"
    write_files(
        target,
        {
            "hoglint-0.1.0.dist-info/RECORD": "hoglint/__init__.py,,0\n",
            "hoglint/__init__.py": "",
            "orjson-1.0.dist-info/RECORD": "orjson/__init__.py,,5\n",
            "orjson/__init__.py": "x = 1",
            ".hoglint-installed": "hoglint-0.1.0.dist-info\norjson-1.0.dist-info\n",
        },
    )
    assert EngineInstalls.whole(target, "0.1.0")
    (target / "orjson" / "__init__.py").unlink()
    assert not EngineInstalls.whole(target, "0.1.0")


def test_a_kept_install_is_whole_only_with_every_distribution_it_listed(tmp_path: Path) -> None:
    """Cache damage that takes a dependency together with its dist-info leaves no RECORD to
    check; the list the install wrote last still names it, so the install is not reused. An
    install without that list is not whole either."""
    target = tmp_path / "target"
    write_files(
        target,
        {
            "hoglint-0.1.0.dist-info/RECORD": "hoglint/__init__.py,,0\n",
            "hoglint/__init__.py": "",
            "orjson-1.0.dist-info/RECORD": "orjson/__init__.py,,5\n",
            "orjson/__init__.py": "x = 1",
            ".hoglint-installed": "hoglint-0.1.0.dist-info\norjson-1.0.dist-info\n",
        },
    )
    assert EngineInstalls.whole(target, "0.1.0")
    shutil.rmtree(target / "orjson")
    shutil.rmtree(target / "orjson-1.0.dist-info")
    assert not EngineInstalls.whole(target, "0.1.0")
    (target / ".hoglint-installed").write_text("hoglint-0.1.0.dist-info\n")
    assert EngineInstalls.whole(target, "0.1.0")
    # A list that is no text is damage too: the install is not whole, never a crash.
    (target / ".hoglint-installed").write_bytes(b"\xff\xfe hoglint-0.1.0.dist-info\n")
    assert not EngineInstalls.whole(target, "0.1.0")
    (target / ".hoglint-installed").unlink()
    assert not EngineInstalls.whole(target, "0.1.0")


@needs_extractor
def test_a_project_python_that_cannot_host_the_engine_names_the_versions(tmp_path: Path) -> None:
    """An installer refuses an engine the project's Python cannot run; compare says which engine
    and which Python, and that it did not judge the change."""
    site = installed_engine(tmp_path)
    refusal = "the current Python version does not satisfy the requires-python of hoglint"
    install = f'sh -c "echo {refusal} >&2; exit 1" {{target}} {{version}}'
    repo = pinned_base(tmp_path, install, CONFIG, ".venv", {})
    compared = hoglint(repo, "compare", "--base", "base", package_root=site, env=without_environment())
    output = compared.stdout + compared.stderr
    assert compared.returncode == 3, output
    version = ".".join(map(str, sys.version_info[:2]))
    assert f"the base engine hoglint==0.1.0 for Python {version}, the project's Python" in output
    assert refusal in output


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
    site = installed_engine(tmp_path)
    install = stub_install(tmp_path, site, silent=False, with_dependencies=True)
    config = CONFIG_WITH_EXTERNAL.replace("[discovery]\n", '[discovery]\npython = "project-env/bin/python"\n', 1)
    repo = pinned_base(tmp_path, install, config, "project-env", EXTERNAL_FILES)
    python = repo / "project-env" / "bin" / "python"

    compared = hoglint(repo, "compare", "--base", "base", package_root=site, env=without_environment())
    assert compared.returncode == 1, compared.stdout + compared.stderr
    assert "code growth (fails) (1)" in compared.stdout
    assert {call[-1] for call in engine_calls(tmp_path / "engine.log")[1:]} == {str(python)}


def test_a_stored_summary_of_other_builtins_is_a_miss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The key's framework part keeps the formula older engines write, so a stored summary
    records the project's builtin names: one a project's Python of another version read is a
    miss, as a name may be a builtin in one and not the other. A summary of an older engine
    records none and is read as before."""
    key = Envelope("tree1", "native-e1", "p1", "f1")
    store = SummaryStore(tmp_path / "cache")
    monkeypatch.setattr(ProjectLookup, "running", stub_site_lookup(tmp_path, ("PythonFinalizationError", "len")))
    recorded = ProjectPython.current().builtins_digest()
    assert store.put(key, ScanSummary(envelope=key, builtins=recorded)) is not None
    assert store.get(key) is not None
    monkeypatch.setattr(ProjectLookup, "running", stub_site_lookup(tmp_path, ("len",)))
    assert store.get(key) is None
    assert store.put(key, ScanSummary(envelope=key)) is not None
    assert store.get(key) is not None


@needs_extractor
def test_summary_key_and_check_read_the_same_project_python(tmp_path: Path) -> None:
    """`summary key` loads only a commit's config, which names no project's Python for the
    lookup; it reads the head config's `[discovery] python` first, so its key is the one `check`
    stores its summary under."""
    record = f"{EXTERNAL}/__init__.py,sha256=a,1\n{EXTERNAL}/core.py,sha256=b,2\n"
    python = project_environment(
        tmp_path / "outside-env", {**EXTERNAL_FILES, f"{EXTERNAL}-1.0.dist-info/RECORD": record}
    )
    config = CONFIG_WITH_EXTERNAL.replace("[discovery]\n", f'[discovery]\npython = "{python}"\n', 1)
    repo = tiny_repo(tmp_path, config)
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "head")
    env = without_environment()
    hoglint(repo, "check", env=env)
    stored = [
        path for path in (repo.parent / f"{repo.name}-cache").rglob("*.json") if path.parents[2].name == "summaries"
    ]
    assert len(stored) == 1, stored
    policy, framework = stored[0].stem.split("-", 1)
    checked = Envelope(stored[0].parent.name, stored[0].parents[1].name, policy, framework).key()
    keyed = hoglint(repo, "summary", "key", env=env)
    assert keyed.stdout.split()[-1:] == [checked], keyed.stdout + keyed.stderr
