"""Prediction must cover changed full-link answers, including unchanged readers."""

from __future__ import annotations

import json
import sqlite3
import weakref
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hoglint.cli import RunMemo
from hoglint.core.memo import PackMemo
from hoglint.core.work import observations, verifying
from hoglint.focused.check import FocusedCheck
from hoglint.ledger.cache import RunStores
from hoglint.ledger.envelope import Envelope
from hoglint.ledger.scan import ScanSummary
from hoglint.native import changes
from hoglint.native.analysis import NativeAnalysis
from hoglint.native.answer_store import Damage, Miss, Reader, connect, publish
from hoglint.native.changes import LinkInputs, NoRoot, Prediction, footprint
from hoglint.native.replay import CountingSummaryStore
from hoglint.native.source import NativeGraphSource
from native.require import native_module

from model_repo.harness import copy_tree, stub_site
from model_repo.recording import record_every_check, without_focus
from model_repo.test_hook_lines import hook
from model_repo.test_hook_output import git, write
from model_repo.test_json_output import run_cli

SOURCE = "posthog/choice.py"
USER = "posthog/importer.py"
OTHER = "posthog/other.py"
IMPORT = "from posthog.target import name\n"
ASSIGN = "name = 1\n"
API = "products/catalog/backend/facade/api.py"
SETTINGS = "posthog/settings/web.py"
BASE = "posthog/base_record.py"


def plant(repo: Path) -> None:
    for path, text in {
        "posthog/target.py": "def name(): pass\n",
        SOURCE: IMPORT + ASSIGN,
        USER: "from posthog.choice import name\nname()\n",
        OTHER: "from posthog.choice import name\nname()\n",
        "posthog/consumer.py": "from products.catalog.backend.facade.api import added\n",
        BASE: "import posthog.target\nfrom dataclasses import dataclass\n@dataclass\nclass Parent:\n    key: int\n",
        "posthog/child.py": "from posthog.base_record import Parent\nclass Child(Parent): pass\n",
    }.items():
        write(repo, path, text)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "seed")


def check(repo: Path, patch: pytest.MonkeyPatch, *, oracle: bool = True, partial: bool = True) -> dict[str, Any]:
    record_every_check(patch)
    patch.setattr(NativeAnalysis, "PARTIAL", partial)
    results: list[dict[str, Any]] = []
    output = repo.parent / "report.json"
    git(repo, "add", "-A")

    def run(enabled: str) -> tuple[int, str, bytes]:
        patch.setenv("HOGLINT_NO_ANSWER_CACHE", "" if enabled == "1" else "1")
        patch.setenv("XDG_CACHE_HOME", str(repo.parent / ("cache" + enabled)))
        output.unlink(missing_ok=True)
        code, text = hook(repo, "--json-out", str(output))
        return code, text, without_focus(output.read_bytes())

    token = observations.set(results)
    comparison = verifying.set(oracle)
    try:
        expected = run("0")
        assert run("1") == expected
    finally:
        verifying.reset(comparison)
        observations.reset(token)
    result = results[-1]
    assert bool(result.get("truth")) == oracle, result.get("full")
    # Rebuilding a lost link store can reuse every item in the independent pack cache.
    assert result["pack_items_run"] >= 0
    assert all(result[key] > 0 for key in ("facts_loaded", "names_resolved", "rows_built"))
    # A leaf without changed rule inputs can reuse even its negative judgments.
    assert result["edges_judged"] > 0 or result["restored_rule_edges"] > 0
    return result


def change_store(tmp_path: Path) -> Path:
    """The change store of `check`'s cached runs. The quick check's index beside it is also named
    `v1.sqlite`, so a glob can find either."""
    return tmp_path / "cache1" / "hoglint" / "changes" / "v1.sqlite"


def compare(before: dict[str, Any], after: dict[str, Any]) -> set[str]:
    assert "full" not in after, after.get("full")
    assert before["tree"] == after["base"]
    assert after.get("graph_differences") == [], (after.get("fallback"), after.get("graph_differences"))
    assert after["reused"] > 0
    assert after["same_root"], after.get("delta_error")
    assert after["encoded_producers"] == len(set(after["executed"]) & after["truth"].keys())
    assert set(after["executed"]) == set(after["dirty"])
    old, new = before["truth"], after["truth"]
    moved = {key for key in old.keys() | new.keys() if old.get(key) != new.get(key)}
    assert moved <= set(after["dirty"]), moved - set(after["dirty"])
    return moved


def test_full_recording_before_opt_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    with stub_site():
        copy_tree(repo)
        plant(repo)
        initial = check(repo, monkeypatch, partial=False)
        assert initial["full_path"] == "cold"
        assert initial["objects_written"] > 0
        write(repo, SOURCE, ASSIGN + IMPORT)
        full = check(repo, monkeypatch, partial=False)
        assert full["full_path"] == "cold"
        assert full["objects_written"] > 0
        git(repo, "commit", "-qm", "record")
        write(repo, USER, "\n" + (repo / USER).read_text())
        selected = check(repo, monkeypatch)
        assert selected["full_path"] == "candidates"
        assert selected["base"] == full["tree"]
        assert selected["graph_differences"] == []
        # A root further than the reach is no root: the run links cold.
        monkeypatch.setattr(changes, "ROOT_REACH", 0)
        write(repo, USER, "\n" + (repo / USER).read_text())
        distant = check(repo, monkeypatch)
        assert distant["full_path"] == "cold"
        assert "changed sources away" in distant["fallback"]


def test_model_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    with stub_site():
        copy_tree(repo)
        plant(repo)
        initial = check(repo, monkeypatch)
        assert initial["pack_items_run"] > 0
        assert initial["full"] == "no compatible ancestor"
        edits = {
            SOURCE: ASSIGN + IMPORT,
            SETTINGS: (repo / SETTINGS).read_text() + '\nINSTALLED_APPS.append("products.fresh.backend")\n',
            USER: "\n" + (repo / USER).read_text(),
            API: (repo / API).read_text() + "\nfrom posthog.target import name as added\n",
            BASE: (repo / BASE).read_text() + "    value: posthog.target.name\n",
            "posthog/test_registry.py": 'import products.depot.backend.temporal as registry\ndef test_patch(monkeypatch):\n    monkeypatch.setattr(registry, "WORKFLOWS", [])\n',
            "products/fresh/backend/facade/temporal.py": "TEMPORAL = []\n",
        }
        for path, text in edits.items():
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            write(repo, path, text)
            got = check(repo, monkeypatch)
            assert path in got["dirty"]
            if path == BASE:
                assert "posthog/child.py" in got["dirty"]
            assert got["full_path"] == "candidates"
            moved = compare(initial, got)
            if path == SOURCE:
                assert {USER, OTHER} <= moved
                assert got["prediction_facts"] == 2
            if path == API:
                assert "posthog/consumer.py" in moved
            git(repo, "restore", "--source=HEAD", "--staged", "--worktree", "--", path)

        write(repo, BASE, (repo / BASE).read_text() + "    value: int\n")
        scalar = check(repo, monkeypatch)
        # A previous variant can evict the base in the bounded cache
        # (even the two versions of one path may share a slot). Repeat
        # this exact pair without intervening writes to require a hit.
        repeated = check(repo, monkeypatch)
        assert repeated["interface_hits"] >= 1
        compare(initial, repeated)
        compare(initial, scalar)
        assert "posthog/child.py" in scalar["dirty"]
        git(repo, "restore", "--source=HEAD", "--staged", "--worktree", "--", BASE)
        restored = check(repo, monkeypatch)
        assert restored["truth"] == initial["truth"]
        # The repeatedly selected parent survives retention even
        # when enough staged variants have displaced older siblings.
        assert not compare(initial, restored)
        assert restored["executed"] == []
        assert restored["link_fact_reads"] == 0
        assert restored["late_hit"]
        (repo / SOURCE).unlink()
        deleted = check(repo, monkeypatch)
        assert SOURCE in compare(initial, deleted)
        git(repo, "restore", "--source=HEAD", "--staged", "--worktree", "--", SOURCE)
        git(repo, "switch", "-qc", "topic")
        write(repo, SOURCE, ASSIGN + IMPORT)
        topic = check(repo, monkeypatch)
        compare(initial, topic)
        git(repo, "commit", "-qm", "topic")
        git(repo, "switch", "-qc", "upstream", "HEAD~1")
        write(repo, BASE, edits[BASE])
        upstream = check(repo, monkeypatch)
        compare(initial, upstream)
        git(repo, "commit", "-qm", "upstream")
        git(repo, "switch", "-q", "topic")
        git(repo, "rebase", "upstream")
        rebased = check(repo, monkeypatch)
        compare(upstream, rebased)


def test_miss_is_fatal() -> None:
    with pytest.raises(AssertionError):
        compare({"tree": "a", "truth": {USER: "old"}}, {"base": "a", "truth": {USER: "new"}, "dirty": []})


def test_unrelated_interning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    with stub_site():
        copy_tree(repo)
        later = "posthog/zzz_lists.py"
        earlier = "posthog/aaa_seed.py"
        write(repo, later, "FIXTURE_ONE = [1]\nFIXTURE_TWO = [2]\n")
        write(repo, earlier, "FIXTURE_ONE = 0\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "seed")
        initial = check(repo, monkeypatch)
        assert initial["pack_items_run"] > 0
        write(repo, earlier, "FIXTURE_TWO = 0\n")
        changed = check(repo, monkeypatch)
        assert later not in compare(initial, changed)

        write(repo, earlier, "FIXTURE_ONE = 0\n")
        write(repo, later, "FIXTURE_ONE = [unknown()]\nFIXTURE_TWO = [2]\n")
        real = check(repo, monkeypatch)
        assert compare(initial, real) == {later}
        real["dirty"].remove(later)
        with pytest.raises(AssertionError, match="zzz_lists"):
            compare(initial, real)


def test_earlier_asker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    with stub_site():
        copy_tree(repo)
        later = "products/zeta/backend/facade/temporal.py"
        earlier = "products/alpha/backend/facade/temporal.py"
        source = "from posthog.registry import ITEMS\nTEMPORAL = [*ITEMS]\n"
        write(repo, "posthog/registry.py", "class Workflow: pass\nITEMS = [Workflow]\n")
        for path in (later, earlier):
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
        write(repo, later, source)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "seed")
        before = check(repo, monkeypatch)
        write(repo, earlier, source)
        assert later in compare(before, check(repo, monkeypatch))


@pytest.mark.parametrize(
    "source",
    ["import sys\nconsume(sys.modules)\n", "from posthog.target import missing\nmissing.__globals__['x'] = 1\n"],
)
def test_every_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    with stub_site():
        copy_tree(repo)
        writer = "posthog/intercept.py"
        write(repo, "posthog/target.py", "x = 0\n")
        write(repo, writer, source)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "seed")
        before = check(repo, monkeypatch)
        write(repo, "posthog/extra.py", "value = 1\n")
        after = check(repo, monkeypatch)
        assert before["truth"][writer] != after["truth"][writer]
        assert after.get("full") == "global module enumeration"


LAZY_API = "products/billing/backend/facade/api.py"
PREFIXED_API = "products/billing/backend/facade/prefixed.py"
PREFIXES = "products/billing/backend/prefixes.py"
PATCH = "products/billing/backend/patch.py"
LAZY_REPO = {
    "products/billing/backend/__init__.py": "",
    "products/billing/backend/logic.py": "class Thing:\n    pass\n",
    "products/billing/backend/other.py": "class Other:\n    pass\n",
    "products/billing/backend/facade/__init__.py": "",
    LAZY_API: (
        "import importlib\n\n"
        'MODULES = {"Thing": "products.billing.backend.logic", "Other": "products.billing.backend.other"}\n\n\n'
        "def __getattr__(name):\n    module = MODULES.get(name)\n    if module is None:\n"
        "        raise AttributeError(name)\n    return getattr(importlib.import_module(module), name)\n"
    ),
    PREFIXES: '_B = "products.billing.backend."\n',
    PREFIXED_API: (
        "import importlib\n\nfrom products.billing.backend.prefixes import _B\n\n"
        '_LAZY = {"Thing": "logic", "Other": "other"}\n\n\n'
        "def __getattr__(name):\n    module = _LAZY.get(name)\n    if module is None:\n"
        "        raise AttributeError(name)\n    return getattr(importlib.import_module(_B + module), name)\n"
    ),
    # A package that loads its `api` module by a relative name anchored at its own `__name__`.
    "products/billing/backend/tools/__init__.py": (
        'import importlib\n\n_TOOLS = {"info": "api"}\n\n\n'
        "def __getattr__(name):\n    submodule = _TOOLS.get(name)\n"
        '    return getattr(importlib.import_module(f".{submodule}", __name__), name)\n'
    ),
    "products/billing/backend/tools/api.py": "def info():\n    return 1\n",
    "posthog/reader.py": "from products.billing.backend.facade.api import Thing\n",
}
LAZY_EDITS: dict[str, dict[str, str | None]] = {
    "module-import": {PATCH: "import products.billing.backend.facade.api\n"},
    # A second file imports the lazy map's name and may change it in place.
    "map-imported": {
        PATCH: 'from products.billing.backend.facade.api import MODULES\n\n\ndef p():\n    MODULES["Thing"] = "x"\n'
    },
    # A star import may bind the map: no changed byte spells its name.
    "map-star": {PATCH: "from products.billing.backend.facade.api import *\n"},
    # A foreign store into the imported prefix.
    "prefix-stored": {PATCH: 'from products.billing.backend import prefixes\n\nprefixes._B = "x"\n'},
    # A foreign `__name__` store into the package a relative load anchors at.
    "relative-name": {PATCH: 'from products.billing.backend import tools\n\ntools.__name__ = "x"\n'},
    # `setattr` into the prefix's module: any name of it may change (a full run).
    "prefix-setattr": {
        PATCH: "from products.billing.backend import prefixes\n\n\ndef p(k, v):\n    setattr(prefixes, k, v)\n"
    },
    # The prefix's own module rebinds it in a function through `global`, or by a module-level loop.
    "prefix-global": {PREFIXES: '_B = "products.billing.backend."\n\n\ndef reset():\n    global _B\n    _B = "x"\n'},
    "prefix-loop": {PREFIXES: '_B = "products.billing.backend."\nfor _B in []:\n    pass\n'},
}


@pytest.mark.parametrize("edit", sorted(LAZY_EDITS))
def test_reverse_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edit: str) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    with stub_site():
        copy_tree(repo)
        seed = dict(LAZY_REPO)
        if edit == "module-import":
            seed[LAZY_API] += "\n__all__ = ['Thing']\n"
            seed[PATCH] = ""
        for path, body in seed.items():
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            write(repo, path, body)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "seed")
        before = check(repo, monkeypatch)
        for path, body in LAZY_EDITS[edit].items():
            assert body is not None
            write(repo, path, body)
        after = check(repo, monkeypatch)
        assert compare(before, after) - LAZY_EDITS[edit].keys()
        git(repo, "commit", "-qm", "edited")
        git(repo, "restore", "--source=HEAD~", "--staged", "--worktree", "--", *LAZY_EDITS[edit])
        assert compare(after, check(repo, monkeypatch)) - LAZY_EDITS[edit].keys()


def test_a_summary_the_check_stored_itself_is_not_a_read_of_stored_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cold check whose HEAD is its own tree stores its summary, then its report reads HEAD's
    findings back: that read reuses nothing an earlier check stored, so it must not count."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    own_env = Envelope("o" * 40, "engine", "policy", "framework")
    other_env = Envelope("e" * 40, "engine", "policy", "framework")
    stores = RunStores({})
    earlier = CountingSummaryStore(stores)
    earlier.put(other_env, ScanSummary(envelope=other_env))
    store = CountingSummaryStore(stores)
    store.put(own_env, ScanSummary(envelope=own_env))
    assert store.get(own_env) is not None
    assert store.reads == 0
    assert store.get(other_env) is not None
    assert store.reads == 1


def test_listing_and_foreign_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    with stub_site():
        copy_tree(repo)
        target = "posthog/target.py"
        link = "posthog/alias.py"
        write(repo, target, "def helper(): return 1\n")
        (repo / link).symlink_to("target.py")
        write(repo, USER, "import posthog.target\ndef use(): return posthog.target.helper()\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "seed")
        before = check(repo, monkeypatch)
        for path, body, expected in [
            ("posthog/patcher.py", "import posthog.target\nposthog.target.helper = None\n", target),
            ("posthog/target.pyi", "def helper() -> int: ...\n", target),
            (target, "def renamed(): pass\n", link),
        ]:
            write(repo, path, body)
            after = check(repo, monkeypatch)
            compare(before, after)
            assert expected in after["dirty"]
            if path == "posthog/patcher.py":
                # The importer reads the binding, only the target reads foreign stores.
                assert USER not in after["dirty"]
            git(repo, "restore", "--source=HEAD", "--staged", "--worktree", "--", path)
        (repo / USER).rename(repo / OTHER)
        assert {USER, OTHER} <= compare(before, check(repo, monkeypatch))
        git(repo, "restore", "--source=HEAD", "--staged", "--worktree", "--", USER, OTHER)
        write(repo, OTHER, "import sys\nconsume(sys.modules)\n")
        assert check(repo, monkeypatch)["full"] == "global condition"


def test_publish_after_prediction_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)

    class Panic(BaseException):
        pass

    def fail(*args: Any, **kwargs: Any) -> None:
        raise Panic("observation failed")

    with stub_site():
        copy_tree(repo)
        plant(repo)
        check(repo, monkeypatch)
        write(repo, SOURCE, ASSIGN + IMPORT)
        with monkeypatch.context() as fault:
            fault.setattr("hoglint.native.changes.Prediction.interfaces", fail)
            recovered = check(repo, fault)
        assert recovered["full"] == "observation failed"
        git(repo, "commit", "-qm", "advance")
        write(repo, SOURCE, IMPORT + ASSIGN)
        compare(recovered, check(repo, monkeypatch))
        store = change_store(tmp_path)
        store.write_bytes(b"not sqlite" * 600)
        fresh = check(repo, monkeypatch)
        assert fresh["full"] == "corrupt database"
        git(repo, "commit", "-qm", "recovered")
        write(repo, SOURCE, ASSIGN + IMPORT)
        compare(fresh, check(repo, monkeypatch))


def test_namespace_boundaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    with stub_site():
        copy_tree(repo)
        write(repo, USER, "import posthog.space\n")
        write(repo, OTHER, "import posthog\n")
        child = "posthog/space/first.py"
        sibling = "posthog/space/second.py"
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "seed")
        before = check(repo, monkeypatch)
        for path, boundary in [(child, True), (sibling, False), (child, False), (sibling, True)]:
            if (repo / path).exists():
                (repo / path).unlink()
            else:
                write(repo, path, "value = 1\n")
            after = check(repo, monkeypatch)
            compare(before, after)
            assert (USER in after["dirty"]) == boundary
            assert OTHER not in after["dirty"]
            git(repo, "commit", "-qm", "change membership")
            before = after


def test_package_shadow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    with stub_site():
        copy_tree(repo)
        write(repo, USER, "from posthog.space import helper\nhelper()\n")
        module = "posthog/space.py"
        package = "posthog/space/__init__.py"
        write(repo, module, "def helper(): pass\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "seed")
        before = check(repo, monkeypatch)
        write(repo, package, "other = 1\n")
        shadow = check(repo, monkeypatch)
        assert USER in compare(before, shadow)
        assert module in shadow["dirty"]
        (repo / module).unlink()
        moved = check(repo, monkeypatch)
        assert USER in compare(before, moved)
        assert moved["truth"][USER] == shadow["truth"][USER]


def test_star_lazy_module_postings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native = native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    with stub_site():
        copy_tree(repo)
        write(repo, SOURCE, 'SETTING = "old"\n')
        write(repo, USER, "from posthog.choice import missing\n")
        write(repo, OTHER, "import posthog.choice\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "seed")
        before = check(repo, monkeypatch)
        with connect(change_store(tmp_path)) as db:
            identity = db.execute("SELECT identity FROM roots").fetchone()[0]
            raw = Reader(db, identity).get("read/posthog.choice")
            assert raw
            paths, groups = json.loads(raw)
            by_kind = {}
            for bit, name, indices in groups:
                assert bit.bit_count() == 1
                if not name:
                    by_kind[native.TRACE_KINDS[bit.bit_length() - 1]] = {paths[i] for i in indices}
            assert USER in by_kind["stars"] & by_kind["lazy"] & by_kind["module"]
            assert OTHER in by_kind["module"] - by_kind["lazy"]
        write(repo, SOURCE, 'SETTING = "new"\n')
        changed = check(repo, monkeypatch)
        compare(before, changed)
        assert not {USER, OTHER}.intersection(changed["dirty"])
        write(repo, SOURCE, "from posthog.registry import *\n")
        star = check(repo, monkeypatch)
        compare(before, star)
        assert USER in star["dirty"]
        assert OTHER not in star["dirty"]


def test_reader_digests(tmp_path: Path) -> None:
    native = native_module()
    git(tmp_path, "init", "-q")

    def digest(source: str) -> dict[str, str]:
        write(tmp_path, SOURCE, source + "\n")
        oid = subprocess.check_output(["git", "-C", str(tmp_path), "hash-object", "-w", SOURCE], text=True).strip()
        [(_, keys, _, _)] = native.blob_interfaces(
            str(tmp_path), [(SOURCE, oid, False)], '{"first_party":["posthog"]}', None
        )
        return dict(keys)

    for original, edited in [
        ("class A(B): pass", "class A(C): pass"),
        ("class A: pass", "class A(metaclass=M): pass"),
        ("class A:\n    x: T", "class A:\n    x: U"),
        ("def A(x: T): pass", "def A(x: U): pass"),
        ("def A()->T: pass", "def A()->U: pass"),
        ("def A(x): pass", "def A(*, x): pass"),
        ("@first\ndef A(): pass", "@other\ndef A(): pass"),
        ("A: T = 1", "A: U = 1"),
        ("A = X", "A = Y"),
        ("from x import A", "from y import A"),
        ("class A:\n    def f(self): self.x = T", "class A:\n    def f(self): self.x = U"),
    ]:
        assert digest(original)["A"] != digest(edited)["A"], original
    for original, edited in [
        ("A = build(one,two)", "A = build(one,three)"),
        ("A = build(k=one)", "A = build(k=two)"),
        ("A = X", "\nA = X"),
        ("def A(): pass", "\ndef A(): pass"),
        ("from x import A", "\nfrom x import A"),
        ("if True:\n A = X", "if True:\n  A = X"),
        ("class A:\n    def f(self):\n        self.x=T", "class A:\n    def f(self):\n\n        self.x=T"),
    ]:
        left, right = digest(original), digest(edited)
        assert left["A"] == right["A"], original
        assert left["<detail>A"] != right["<detail>A"], original


def test_unrelated_class(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    with stub_site():
        copy_tree(repo)
        write(repo, SOURCE, "class Parent: pass\nsetting = 1\n")
        write(repo, USER, "from posthog.choice import Parent\nclass Child(Parent): pass\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "seed")
        before = check(repo, monkeypatch)
        write(repo, SOURCE, "class Parent: pass\nsetting = 2\n")
        after = check(repo, monkeypatch)
        compare(before, after)
        assert USER not in after["dirty"]


BUILDER = "posthog/builder.py"
BUILD = (
    "from posthog.rec import Rec\ndef build():\n    from posthog.records import Config\n    return Config(model=Rec)\n"
)
HANDED = BUILD.replace("posthog.records", "posthog.other_records")


def plant_handed_callee(repo: Path) -> None:
    """A builder hands a record class to a config. Handing it to another config (`HANDED`) changes
    what the builder writes about the record, and that reaches the record's reader (`USER`) only
    through what a link round wrote."""
    record = "from dataclasses import dataclass\n@dataclass\nclass "
    write(repo, "posthog/rec.py", record + 'Rec:\n    KIND = "a"\n')
    write(repo, "posthog/records.py", record + "Config:\n    model: type\n")
    write(repo, "posthog/other_records.py", record + "Config(metaclass=type):\n    model: type\n")
    write(repo, BUILDER, BUILD)
    write(repo, USER, "from posthog.rec import Rec\nITEMS = [Rec.KIND]\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "seed")


def test_handed_local_callee(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    with stub_site():
        copy_tree(repo)
        plant_handed_callee(repo)
        before = check(repo, monkeypatch)
        write(repo, BUILDER, HANDED)
        after = check(repo, monkeypatch)
        assert USER in compare(before, after)

        # Negative control: preserve every key and erase only Touched values.

        touched = 1 << native_module().TRACE_KINDS.index("touched")

        def erase(data: bytes | None) -> dict[tuple[str, str, int], str]:
            return {key: "" if key[2] == touched else value for key, value in footprint(data).items()}

        monkeypatch.setattr("hoglint.native.changes.footprint", erase)
        narrow = check(repo, monkeypatch)
        assert narrow["truth"] == after["truth"]
        assert narrow["base"] == before["tree"]
        assert USER not in narrow["dirty"]
        assert "sequences" in narrow["graph_differences"]
        assert "producer_effects" in narrow["graph_differences"]
        assert narrow["fallback"] == "graph mismatch"


@pytest.mark.parametrize("kind", ["memo", "class-stored", "loader", "touched"])
def test_same_writer_new_value(tmp_path: Path, kind: str) -> None:
    native = native_module()
    bit = 1 << native.TRACE_KINDS.index(kind)
    snap = LinkInputs(tmp_path, "head", {}, set(), [], "", None, "")
    name = "" if kind == "loader" else "Thing"

    def parts(value: str) -> Any:
        return native.Sections(
            {
                "writes/" + SOURCE: json.dumps([["pkg", name, bit, value]]).encode(),
                "answer/" + SOURCE: b"body",
                "read/pkg": json.dumps([[USER], [[bit, name, [0]]]]).encode(),
            }
        )

    with connect(tmp_path / "store") as db:
        publish(db, "seed", parts("old"), "a")
        for value, expected in (("old", {SOURCE}), ("new", {SOURCE, USER})):
            probe = Prediction(Reader(db, "seed"), native, snap, parts(value))
            probe.add(SOURCE)
            probe.propagate()
            assert probe.dirty == expected


def test_a_damaged_root_keeps_the_count_of_encoded_producers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)

    def damaged(*args: Any) -> Any:
        raise Damage("missing page")

    with stub_site():
        copy_tree(repo)
        plant(repo)
        check(repo, monkeypatch, oracle=False)
        write(repo, SOURCE, ASSIGN + IMPORT)
        monkeypatch.setattr(changes, "Overlay", damaged)
        partial = check(repo, monkeypatch, oracle=False)
    assert partial["delta_error"] == "missing page"
    assert partial["encoded_producers"] == len(partial["executed"])


def test_partial_without_oracle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    with stub_site():
        copy_tree(repo)
        plant(repo)
        check(repo, monkeypatch, oracle=False)
        write(repo, SOURCE, ASSIGN + IMPORT)
        partial = check(repo, monkeypatch, oracle=False)
        assert partial["reused"] > 0
        assert USER in partial["executed"]
        assert "fallback" not in partial
        assert "graph_differences" not in partial
        assert partial["encoded_producers"] == len(partial["executed"])
        assert "delta_error" not in partial
        path = change_store(tmp_path)
        with connect(path) as db, db:
            db.execute("DELETE FROM objects")
        recovered = check(repo, monkeypatch, oracle=False)
        assert recovered["fallback"] == "missing section"
        git(repo, "commit", "-qm", "recovered")
        write(repo, SOURCE, IMPORT + ASSIGN)
        assert check(repo, monkeypatch, oracle=False)["reused"] > 0


@pytest.mark.parametrize("aspect", ["position", "default"])
def test_detail_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, aspect: str) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    with stub_site():
        copy_tree(repo)
        if aspect == "position":
            source = "products/catalog/backend/temporal/acts.py"
            (repo / source).parent.mkdir(parents=True, exist_ok=True)
            reader = "products/catalog/backend/facade/temporal.py"
            (repo / reader).parent.mkdir(parents=True, exist_ok=True)
            body = "from temporalio import activity\n@activity.defn\nasync def run_thing(): pass\n"
            changed = "\n" + body
            key = "<detail>run_thing"
            write(
                repo, reader, "from products.catalog.backend.temporal.acts import run_thing\nWORKFLOWS = [run_thing]\n"
            )
        else:
            source = "posthog/configuration.py"
            reader = USER
            body = "from dataclasses import dataclass, field\n@dataclass\nclass Config:\n    model: type = field(default=int)\n"
            changed = body.replace("default=int", "default=unknown()")
            key = "<detail>Config"
            write(repo, "posthog/rec.py", 'from dataclasses import dataclass\n@dataclass\nclass Rec:\n    KIND = "a"\n')
            write(
                repo,
                "posthog/builder.py",
                "from posthog.rec import Rec\nfrom posthog.configuration import Config\nitem = Config(model=Rec)\n",
            )
            write(repo, reader, "from posthog.rec import Rec\nITEMS = [Rec.KIND]\n")
        write(repo, source, body)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "seed")
        before = check(repo, monkeypatch)
        write(repo, source, changed)
        after = check(repo, monkeypatch)
        assert reader in compare(before, after)
        real = Prediction.interfaces

        def erase(
            self: Prediction, old: dict[str, str], new: dict[str, str]
        ) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, str]]]:
            pair = real(self, old, new)
            for values in pair:
                if source in values:
                    del values[source][key]
            return pair

        monkeypatch.setattr(Prediction, "interfaces", erase)
        narrow = check(repo, monkeypatch)
        assert narrow["truth"] == after["truth"]
        assert reader not in narrow["dirty"]
        assert "producer_effects" in narrow["graph_differences"]


def test_used_through_unchanged_alias(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    with stub_site():
        copy_tree(repo)
        watcher = "products/billing/backend/watcher.py"
        for path, body in {
            **LAZY_REPO,
            watcher: "import products.billing.backend.facade.api as provider\n",
        }.items():
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            write(repo, path, body)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "seed")
        before = check(repo, monkeypatch)
        # Excluding the map changes the second Used question from a
        # star to a plain import. Only the untouched watcher supplies it.
        write(repo, LAZY_API, LAZY_REPO[LAZY_API] + "\n__all__ = ['Thing']\n")
        after = check(repo, monkeypatch)
        assert LAZY_API in compare(before, after)
        assert after["link_fact_reads"] < 50
        git(repo, "commit", "-qm", "restrict exports")
        write(repo, watcher, "")
        restored = check(repo, monkeypatch)
        assert LAZY_API in compare(after, restored)
        assert restored["link_fact_reads"] < 50


def test_sharded_readers(tmp_path: Path) -> None:
    native = native_module()
    snap = LinkInputs(tmp_path, "head", {}, set(), [], "", None, "")
    values = {"read/pkg": b'{"shards":16}'}
    for i in range(16):
        values[f"shard/{i}/pkg"] = json.dumps([[f"file{i}"], [[1, "Thing", [0]]]]).encode()
    with connect(tmp_path / "store") as db:
        parts = native.Sections(values)
        publish(db, "seed", parts, "a")
        probe = Prediction(Reader(db, "seed"), native, snap, parts)
        assert list(probe.readers("pkg")) == [("Thing", f"file{i}", 1) for i in range(16)]
        del values["shard/5/pkg"]
        publish(db, "bad", native.Sections(values), "a")
        with pytest.raises(Miss, match="missing posting shard"):
            list(Prediction(Reader(db, "bad"), native, snap, parts).readers("pkg"))


def test_seeded_demand(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    with stub_site():
        copy_tree(repo)
        plant(repo)
        previous = check(repo, monkeypatch)
        for text, expected in [
            ("from posthog.choice import name\nname()  # same reads\n", 1),
            ("from posthog.base_record import Parent\nclass More(Parent): pass\n", 1),
            ("from posthog.base_record import Parent\nclass More(Parent): pass  # same reads\n", 1),
        ]:
            write(repo, USER, text)
            current = check(repo, monkeypatch)
            compare(previous, current)
            assert current["attempts_per_round"] == [expected]
            (trials,) = current["discarded_trials"]
            assert len(trials) == expected - 1
            if text.endswith("pass\n"):
                assert "posthog/base_record.py" in current["fetched"][0]
            git(repo, "commit", "-qm", "advance")
            previous = current


def test_hook_closes_databases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    # Keep every connection alive so finalizers cannot mask a missed close.
    opened: list[tuple[str, sqlite3.Connection]] = []
    original = sqlite3.connect

    def track(path: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = original(path, *args, **kwargs)
        opened.append((Path(path).parent.name, connection))
        return connection

    with stub_site():
        copy_tree(repo)
        plant(repo)
        monkeypatch.setattr(sqlite3, "connect", track)
        check(repo, monkeypatch)
        # Exercise the next daily prune with both databases populated.
        for mark in tmp_path.glob("cache*/hoglint/*/*.sqlite.pruned"):
            mark.write_text("2000-01-01")
        write(repo, USER, (repo / USER).read_text() + "# warm\n")
        check(repo, monkeypatch)
    assert {"facts", "memo", "changes"} <= {name for name, _ in opened}
    leaked = []
    for name, db in opened:
        try:
            db.execute("SELECT 1")
        except sqlite3.ProgrammingError:
            continue
        leaked.append(name)
        db.close()
    assert not leaked
    # Python cannot see the binding's lazy SQLite reader. On Linux check
    # its files too, including a WAL that has already been unlinked.
    descriptors = Path("/proc/self/fd")
    if descriptors.is_dir():
        retained = []
        for fd in descriptors.iterdir():
            try:
                path = fd.readlink()
            except FileNotFoundError:
                continue
            if path.is_relative_to(tmp_path) and ".sqlite" in path.name:
                retained.append(path)
        assert not retained


def test_reverse_shard_transition(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    with stub_site():
        copy_tree(repo)
        plant(repo)
        initial = check(repo, monkeypatch)
        assert initial["pack_items_run"] > 0
        write(repo, USER, "from posthog.target import " + ", ".join(f"symbol{i}" for i in range(2100)) + "\n")
        wide = check(repo, monkeypatch)
        compare(initial, wide)
        git(repo, "commit", "-qm", "wide")
        with connect(change_store(tmp_path)) as db:
            identity = db.execute("SELECT identity FROM roots ORDER BY id DESC LIMIT 1").fetchone()[0]
            assert Reader(db, identity).get("read/posthog.target") == b'{"shards":16}'
        opened = []
        get = Reader.get

        def track(reader: Reader, key: str) -> bytes | None:
            if key.startswith("shard/") and key.endswith("/posthog.target"):
                opened.append(key)
            return get(reader, key)

        monkeypatch.setattr(Reader, "get", track)
        write(repo, USER, "from posthog.target import " + ", ".join(f"symbol{i}" for i in range(2101)) + "\n")
        edited = check(repo, monkeypatch)
        compare(wide, edited)
        assert len(set(opened)) == 1
        git(repo, "commit", "-qm", "wider")
        (repo / USER).unlink()
        compare(edited, check(repo, monkeypatch))


@pytest.mark.parametrize("propagate", [False, True])
def test_foreign_chain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, propagate: bool) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    with stub_site():
        copy_tree(repo)
        for i in range(3):
            write(repo, f"posthog/chain{i}.py", f"from posthog.chain{i + 1} import Parent\n")
        write(repo, "posthog/chain3.py", "class Parent: pass\n")
        builder = "posthog/builder.py"
        body = "from posthog.rec import Rec\ndef build():\n    from posthog.records import Config\n    return Config(model=Rec)\n"
        write(repo, builder, body)
        write(repo, "posthog/rec.py", "from dataclasses import dataclass\n@dataclass\nclass Rec:\n    KIND = 'a'\n")
        write(repo, "posthog/records.py", "class Config: pass\n")
        write(repo, "posthog/other_records.py", "class Config(metaclass=type): pass\n")
        write(repo, "posthog/watcher.py", "from posthog.rec import Rec\nITEMS = [Rec.KIND]\n")
        plant(repo)
        before = check(repo, monkeypatch)
        write(
            repo,
            builder if propagate else USER,
            (body.replace("posthog.records", "posthog.other_records") if propagate else "")
            + "from posthog.chain0 import Parent\nclass More(Parent): pass\n",
        )
        after = check(repo, monkeypatch)
        compare(before, after)
        attempts = after["attempts_per_round"]
        assert len(attempts) == 1 + int(propagate), attempts
        if propagate:
            assert attempts[1] == 1, attempts
        assert attempts[0] == 1, attempts
        assert "posthog/chain3.py" in after["fetched"][0]
        if propagate:
            assert not set(after["fetched"][0]).intersection(after["fetched"][1])


@pytest.mark.parametrize("part", ["inputs", "scopes", "late"])
def test_one_file_demand(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, part: str) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    with stub_site():
        copy_tree(repo)
        for i in range(90):
            write(repo, f"posthog/unrelated{i}.py", "class Unrelated: pass\nprint(Unrelated.name)\n")
        write(repo, SOURCE, "class Only: pass\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "seed")
        before = check(repo, monkeypatch)
        write(repo, SOURCE, "class Only:\n    N = 1\n")
        after = check(repo, monkeypatch)
        compare(before, after)
        assert after["executed"] == [SOURCE]
        if part == "inputs":
            assert after.get("input_records", after["reused"]) <= 4
            assert after["input_probes"] > 0
            assert after["input_absent"] > 0
            assert after["selected_ops"] == 0
            assert after["flag_records"] == 1
            assert after["projected_columns"] == 0
        elif part == "scopes":
            assert after["layout_records"] == 1
            assert after["reused_layout"]
            assert after["scope_index_rows"] <= 1
            assert after["scope_index_hit"] == 1
        else:
            assert after["link_fact_reads"] <= 4
            assert after["late_facts"] == 0
            assert after["late_hints"] > 0


def test_global_flags_stay_small(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    with stub_site():
        copy_tree(repo)
        write(repo, USER, "import sys\nconsume(sys.modules)\n")
        write(repo, SOURCE, "class Only: pass\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "seed")
        before = check(repo, monkeypatch)
        write(repo, SOURCE, "class Only:\n    N=1\n")
        after = check(repo, monkeypatch)
        compare(before, after)
        assert after["input_records"] <= 4
        assert after["flag_bytes"] < 256


@pytest.mark.parametrize(
    ("path", "before", "after"),
    [
        (SOURCE, "class Only: pass\n", "class Only:\n    N=1\n"),
        (SOURCE, "class Only: pass\n", "from posthog.target import name\nname()\n"),
        (API, "def last(): pass\n", "last = 1\n"),
        (
            API,
            "from posthog.target import name, other\n__all__ = ['name']\n",
            "from posthog.target import name, other\n__all__ = ['other']\n",
        ),
    ],
)
def test_writer_views(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, before: str, after: str) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    with stub_site():
        copy_tree(repo)
        write(repo, "posthog/target.py", "def name(): pass\ndef other(): pass\n")
        # These imports are not export surfaces or pack additions.
        for n in range(120):
            write(repo, f"posthog/private{n}.py", "import os\nclass Hidden: pass\n")
        write(repo, path, before)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "seed")
        cold = check(repo, monkeypatch)
        opened = []
        get = Reader.get

        def track(self: Reader, key: str) -> bytes | None:
            if key.startswith(("state/", "rows/", "outputs/")):
                opened.append(key)
            return get(self, key)

        monkeypatch.setattr(Reader, "get", track)
        write(repo, path, after)
        warm = check(repo, monkeypatch)
        compare(cold, warm)
        assert not opened
        assert warm["projected_columns"] == 0

        assert warm["binding_lists"] < 120
        assert warm["coverage_hash_entries"] == 0
        assert warm["coverage_postings"] > 0


def test_unchanged_writer_pages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    with stub_site():
        copy_tree(repo)
        plant(repo)
        check(repo, monkeypatch, oracle=False)
        get = Reader.get
        reads: list[str] = []

        def track(reader: Reader, key: str) -> bytes | None:
            if key.startswith(("views/", "query/")):
                reads.append(key)
            return get(reader, key)

        monkeypatch.setattr(Reader, "get", track)
        before = (repo / SOURCE).read_text()
        write(repo, SOURCE, before + "\n# comment\n")
        warm = check(repo, monkeypatch, oracle=False)
        assert not warm.get("fallback")
        assert SOURCE in warm["executed"]
        assert reads
        assert len(reads) == len(set(reads))
        assert warm["view_writes"] == warm["query_writes"] == 0
        reads.clear()
        write(repo, SOURCE, "\n" + before)
        shifted = check(repo, monkeypatch, oracle=False)
        assert not shifted.get("fallback")
        assert shifted["view_writes"] == 1
        assert shifted["query_writes"] == 0


def test_new_readers_do_not_discard_a_large_batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    with stub_site():
        copy_tree(repo)
        record = "from dataclasses import dataclass\n@dataclass\nclass "
        write(repo, "posthog/rec.py", record + 'Rec:\n    KIND = "a"\n')
        write(repo, "posthog/records.py", record + "Config:\n    model: type\n")
        write(
            repo,
            "posthog/builder.py",
            "from posthog.rec import Rec\nfrom posthog.records import Config\nitem = Config(model=Rec)\n",
        )
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "seed")
        before = check(repo, monkeypatch)
        for i in range(32):
            write(repo, f"posthog/reader_{i}.py", "from posthog.rec import Rec\nITEMS = [Rec.KIND]\n")
        after = check(repo, monkeypatch)
        compare(before, after)
        assert not any(after["discarded_trials"]), after["discarded_trials"]
        assert after["seeded_inputs"] > 0
        # The added files change their blob, owner and module keys, the
        # shared prefix and the inventory. No clean sibling is republished.
        assert 0 < after["listing_updates"] <= 3 * 32 + 2
        assert after["listing_rebuilds"] == 1


def test_plain_check_on_clean_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    with stub_site():
        copy_tree(repo)
        plant(repo)
        code, out, err = run_cli(repo, "check")
        assert code in (0, 1), (out, err)
        assert not (tmp_path / "cache/hoglint/changes").exists()


def summary_manifests(cache: Path) -> dict[str, bytes]:
    """The summary manifests a cache holds, by path under the store. A manifest names each of its
    sections by the digest of its content, so two equal manifests are two equal summaries."""
    root = cache / "hoglint" / "summaries"
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*.json")}


def test_compare_head_links_cold_beside_a_stored_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`compare`'s head run links cold even when a first run stored a root of a nearby tree: it
    prints and stores what a cold head run prints and stores, and publishes nothing. Its summary
    answers the push, and a partial link is proven equal to a cold one only on this repository.
    The model repository's policy has a level a group claims, so its compare always runs the
    head."""
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    linked: list[dict[str, Any]] = []
    partial = changes.partial

    def track(active: changes.Capture, *args: Any) -> Any:
        linked.append(dict(active.work or {}))
        return partial(active, *args)

    with stub_site():
        copy_tree(repo)
        plant(repo)
        check(repo, monkeypatch, partial=False)
        write(repo, USER, "\n" + (repo / USER).read_text())
        git(repo, "commit", "-qam", "edit")
        monkeypatch.setattr(changes, "partial", track)
        store = change_store(tmp_path)
        with connect(store) as db:
            roots = db.execute("SELECT count(*) FROM roots").fetchone()[0]

        def compare(store_on: bool) -> tuple[int, str, set[str], dict[str, bytes]]:
            """The exit, the JSON, the manifests the compare added, and every manifest after it."""
            cache = tmp_path / ("cache1" if store_on else "cache0")
            monkeypatch.setenv("HOGLINT_NO_ANSWER_CACHE", "" if store_on else "1")
            monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
            before = summary_manifests(cache)
            code, out, err = run_cli(repo, "compare", "--base", "HEAD^1", "--json")
            assert code in (0, 1), (out, err)
            after = summary_manifests(cache)
            return code, out, after.keys() - before.keys(), after

        cold_code, cold, cold_added, cold_manifests = compare(False)
        code, out, added, manifests = compare(True)
        assert (code, out) == (cold_code, cold)
        assert linked == []
        # The head's summary is new to both stores, and the same.
        head = added & cold_added
        assert head
        assert {path: manifests[path] for path in head} == {path: cold_manifests[path] for path in head}
        with connect(store) as db:
            assert db.execute("SELECT count(*) FROM roots").fetchone()[0] == roots


def test_a_hand_off_writes_nothing_to_the_change_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A hand-off links from the root a first run stored and writes nothing to the change store:
    no root, no interface row and no late hint. Those slots are bounded, and the quick check's
    memo uses them too."""
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    linked: list[dict[str, Any]] = []
    partial = changes.partial

    def track(active: changes.Capture, *args: Any) -> Any:
        result = partial(active, *args)
        linked.append(dict(active.work or {}))
        return result

    def stored(store: Path) -> tuple[int, list[tuple[int, bytes]]]:
        with connect(store) as db:
            roots = db.execute("SELECT count(*) FROM roots").fetchone()[0]
            return roots, db.execute("SELECT slot, digest FROM interfaces ORDER BY slot").fetchall()

    with stub_site():
        copy_tree(repo)
        plant(repo)
        check(repo, monkeypatch, partial=False)
        store = change_store(tmp_path)
        before = stored(store)
        write(repo, USER, "from posthog.target import name\nname()\n")
        git(repo, "add", "-A")
        monkeypatch.setattr(changes, "partial", track)
        monkeypatch.setattr(FocusedCheck, "run", lambda self: self.full_check("a hand-off"))
        monkeypatch.setenv("HOGLINT_NO_ANSWER_CACHE", "")
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache1"))
        code, text = hook(repo)
        assert code < 3, text
        assert [work["full_path"] for work in linked] == ["candidates"]
        assert stored(store) == before


def test_a_hand_off_keeps_pack_subscriptions_only_when_it_links_from_the_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hand-off that links from the first run's root reuses pack outputs through the staged
    subscriptions the first run kept. One the bound sends cold links as a plain full check does,
    so it reuses them through item frames: on a cold link the subscription steps cost more than
    frames do."""
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    hand_offs: list[tuple[str, bool]] = []
    pack_memo = NativeGraphSource.pack_memo

    def kept(self: NativeGraphSource, options: Any, build: Any, config_key: str) -> PackMemo | None:
        memo = pack_memo(self, options, build, config_key)
        reader = options.capture
        if reader is not None and not reader.publish:
            hand_offs.append((reader.work["full_path"], memo is not None and memo.staged))
        return memo

    with stub_site():
        copy_tree(repo)
        plant(repo)
        check(repo, monkeypatch, partial=False)
        write(repo, USER, "\n" + (repo / USER).read_text())
        git(repo, "add", "-A")
        monkeypatch.setattr(NativeGraphSource, "pack_memo", kept)
        monkeypatch.setattr(FocusedCheck, "run", lambda self: self.full_check("a hand-off"))
        monkeypatch.setenv("HOGLINT_NO_ANSWER_CACHE", "")
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache1"))
        code, text = hook(repo)
        assert code < 3, text
        monkeypatch.setattr(changes, "ROOT_REACH", 0)
        code, text = hook(repo)
        assert code < 3, text
    assert hand_offs == [("candidates", True), ("cold", False)]


def test_a_selection_past_the_bound_links_cold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One changed source is within reach, but the readers it adds can make the selection wide:
    past `ROOT_SELECTION` the run links cold and says why."""
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    with stub_site():
        copy_tree(repo)
        plant(repo)
        check(repo, monkeypatch)
        # The new order rebinds `name`, so both of its importers join the selection.
        write(repo, SOURCE, ASSIGN + IMPORT)
        selected = check(repo, monkeypatch)
        assert selected["full_path"] == "candidates"
        assert selected["changed_sources"] == 1
        assert {SOURCE, USER, OTHER} <= set(selected["dirty"])
        monkeypatch.setattr(changes, "ROOT_SELECTION", len(selected["dirty"]) - 1)
        wide = check(repo, monkeypatch)
        assert wide["full_path"] == "cold"
        assert wide["fallback"] == f"the selection from the stored root is {len(selected['dirty'])} sources"


def test_a_selection_that_grows_past_the_bound_links_cold_once_the_round_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What a link round writes can add readers that lift the selection past `ROOT_SELECTION`.
    The run then links cold, and only once that round's link is gone: both at once would hold two
    links in memory."""
    native = native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *args, **kwargs: None)
    link_blobs = native.link_blobs
    rounds: list[weakref.ref[Any]] = []
    alive: list[bool] = []

    class Round:
        """A link round's link, which a weak reference can follow (a native link cannot)."""

        def __init__(self, link: Any) -> None:
            self.link = link

        def __getattr__(self, name: str) -> Any:
            return getattr(self.link, name)

    def tracked(*args: Any, **kwargs: Any) -> Any:
        if "dirty" not in kwargs:
            alive.append(any(link() is not None for link in rounds))
            return link_blobs(*args, **kwargs)
        link, counts = link_blobs(*args, **kwargs)
        held = Round(link)
        rounds.append(weakref.ref(held))
        return held, counts

    with stub_site():
        copy_tree(repo)
        plant_handed_callee(repo)
        check(repo, monkeypatch, oracle=False)
        write(repo, BUILDER, HANDED)
        grown = check(repo, monkeypatch, oracle=False)
        assert grown["full_path"] == "candidates"
        assert grown["rounds"] == 2
        assert USER in grown["dirty"]
        monkeypatch.setattr(changes, "ROOT_SELECTION", len(grown["dirty"]) - 1)
        monkeypatch.setattr(native, "link_blobs", tracked)
        late = check(repo, monkeypatch, oracle=False)
    assert late["full_path"] == "cold"
    assert late["fallback"] == f"the selection from the stored root is {len(grown['dirty'])} sources"
    assert len(rounds) == 1
    assert alive
    assert not any(alive)


def test_a_far_root_is_dropped_before_its_blobs_are_read(tmp_path: Path) -> None:
    """The reach counts the changed sources from the two trees, so a root too far away costs no
    read of its stored blobs. A source whose mode alone changed is no changed source."""
    native = native_module()
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    write(repo, SOURCE, ASSIGN)

    def staged(*args: str) -> str:
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    git(repo, "add", "-A")
    base = staged("write-tree")
    with connect(tmp_path / "store") as db:
        publish(db, "seed", native.Sections({"blob/" + SOURCE: staged("rev-parse", ":" + SOURCE).encode()}), "a")

        def prediction() -> Prediction:
            git(repo, "add", "-A")
            snap = LinkInputs(
                repo, staged("write-tree"), {SOURCE: staged("rev-parse", ":" + SOURCE)}, set(), [], "", None, ""
            )
            probe = Prediction(Reader(db, "seed"), native, snap, native.Sections({}))
            probe.reach = 0
            return probe

        (repo / SOURCE).chmod(0o755)
        moved = prediction()
        moved.sources(base)
        assert moved.work["changed_sources"] == 0
        write(repo, SOURCE, IMPORT + ASSIGN)
        far = prediction()
        directory = far.reader.bytes_read
        with pytest.raises(NoRoot, match=r"^the stored root is 1 changed sources away$"):
            far.sources(base)
        assert far.reader.bytes_read == directory
