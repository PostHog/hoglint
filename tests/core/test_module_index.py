"""The module index packs read (`TracedModuleIndex`): the link's index (src/link/paths.rs) through
the binding, each answer a read the pack memo checks again."""

from __future__ import annotations

from hoglint.core.config import CoreConfig
from hoglint.core.memo import Tracer
from native.require import native_module

from core.support import SITE, Repo

FILES = [
    "app/__init__.py",
    "app/models.py",
    "app/models.pyi",
    "app/types.pyi",
    "ns/pkg/mod.py",
    "pb/__init__.py",
    "pb/dup.py",
    "pb/dup/__init__.py",
    "pb/dup/x.py",
    "pb/stub.pyi",
    "pb/stub/__init__.pyi",
    "six.py",
    "src/tool/__init__.py",
    f"{SITE}six.py",
    f"{SITE}django/__init__.py",
    f"{SITE}django/db/models.py",
]


def linked_index():
    linked = Repo({path: {} for path in FILES}).link(CoreConfig(source_roots=(".", "src")))
    return linked, linked.build.index


def test_repo_files_win_over_site_packages_and_py_over_pyi() -> None:
    _, index = linked_index()
    assert dict(dict.items(index.path_of)) == {
        "app": "app/__init__.py",
        "app.models": "app/models.py",
        "ns.pkg.mod": "ns/pkg/mod.py",
        "pb": "pb/__init__.py",
        "pb.dup": "pb/dup/__init__.py",
        "pb.dup.x": "pb/dup/x.py",
        "six": "six.py",
        "tool": "src/tool/__init__.py",
        "app.types": "app/types.pyi",
        "pb.stub": "pb/stub/__init__.pyi",
        "django": f"{SITE}django/__init__.py",
        "django.db.models": f"{SITE}django/db/models.py",
    }
    assert index.module_of[f"{SITE}six.py"] == "six"
    assert index.stub_of == {"app.models": "app/models.pyi"}
    assert index.repo_heads == frozenset({"app", "ns", "pb", "six", "tool"})
    assert set(index.repo_modules) == {
        *("app", "app.models", "app.types", "ns.pkg.mod", "six", "tool"),
        *("pb", "pb.dup", "pb.dup.x", "pb.stub"),
    }


def test_a_package_wins_over_a_module_of_its_name_as_cpython_imports_it() -> None:
    """With `pb/dup.py` and `pb/dup/__init__.py`, `import pb.dup` loads the package."""
    _, index = linked_index()
    assert index.path_of["pb.dup"] == "pb/dup/__init__.py"
    assert index.is_package("pb.dup")
    assert index.path_of["pb.stub"] == "pb/stub/__init__.pyi"
    assert index.is_package("pb.stub")


def test_a_directory_without_an_init_is_a_namespace_package() -> None:
    _, index = linked_index()
    exists = {"ns": True, "ns.pkg": True, "django.db": True, "nope": False, "app.nope": False}
    assert {module: index.exists(module) for module in exists} == exists
    package = {"ns": True, "ns.pkg": True, "django.db": True, "app": True, "app.models": False, "nope": False}
    assert {module: index.is_package(module) for module in package} == package
    assert not index.is_file_module("ns")


def test_module_names_need_no_link() -> None:
    names = native_module().module_names([".", "src"], ["app/__init__.py", "src/tool/cli.py", "app/models.pyi"])
    assert names == ["app", "tool.cli", "app.models"]


def test_each_answer_is_a_read_another_build_answers_the_same() -> None:
    linked, index = linked_index()
    tracer = Tracer()
    linked.build.trace_with(tracer)
    with tracer.frame() as frame:
        index.exists("ns.pkg")
        index.is_package("app")
        index.is_file_module("six")
        _ = index.module_of["app/models.py"]
    stored = tracer.stored_reads(frame)
    assert stored is not None
    assert {(kind, key) for kind, key, _ in stored} == {
        ("module-exists", "ns.pkg"),
        ("module-package", "app"),
        ("module-path", "six"),
        ("path-module", "app/models.py"),
    }
    again, _ = linked_index()
    checker = Tracer()
    again.build.trace_with(checker)
    assert all(checker.current(kind, key) == found for kind, key, found in stored)
