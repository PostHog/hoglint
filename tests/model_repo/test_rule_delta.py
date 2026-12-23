"""An untouched importer still observes withdrawal and restoration of a public binding."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from hoglint.cli import RunMemo
from hoglint.core.memo import MEMO_FILL
from hoglint.native.rules import JudgedRows, NativeRuleContext
from hoglint.plugins import MemoryPackStore
from hoglint.rules.rule_store import RuleImage, RuleImages

from model_repo.recording import compare_rules, latest, without_focus  # noqa: F401 - the fixture
from model_repo.test_hook_lines import INVENTORY_API, MAY_HAVE_CAUSED, base, hook, repo  # noqa: F401
from model_repo.test_hook_output import EXCEPTION, ONE_FINDING, git, write


def test_remote_binding(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811 - imported fixture
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    out = tmp_path / "out"
    caller = repo / "posthog/api/stock_report.py"
    original = caller.read_bytes()
    source = (repo / INVENTORY_API).read_text()
    hidden = source.replace("import restock_threshold as restock_threshold", "import restock_threshold")

    def check(enabled: bool) -> tuple[int, str, bytes]:
        monkeypatch.setenv("HOGLINT_NO_ANSWER_CACHE", "" if enabled else "1")
        monkeypatch.setenv("HOGLINT_PACK_MEMO", "" if enabled else "off")
        code, text = hook(repo, "--json-out", str(out))
        return code, text.replace(MEMO_FILL, ""), without_focus(out.read_bytes())

    check(True)
    work: list[dict[str, Any]] = []
    for value in (hidden, source, hidden):
        write(repo, INVENTORY_API, value)
        git(repo, "add", "-A")
        expected = check(False)
        assert check(True) == expected
        assert caller.read_bytes() == original
        assert (MAY_HAVE_CAUSED in expected[1]) == (value == hidden), expected[1]
        work.append(latest())
        git(repo, "commit", "-qm", "change export")
    assert max(step["edges_judged"] for step in work) <= 5000


@pytest.mark.parametrize("risk", [4, 5, 6, 7, 8])
def test_rule_transitions(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, risk: int) -> None:  # noqa: F811 - imported fixture
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    out = tmp_path / "result"
    preset = "tools/hoglint/presets/posthog.toml"
    policy = (repo / preset).read_text()
    left = "products/catalog/backend/aa_tie.py"
    right = "products/inventory/backend/aa_tie.py"
    imports = "import products.inventory.backend.aa_tie\n" * 4
    registry = "products/catalog/backend/facade/temporal.py"
    clash = '\n[[assign]]\nmatch="products/inventory/**"\nset={package="other"}\n'
    exception = EXCEPTION.format(reason='reason = "review this dependency"\n')
    entry = "hoglint.exceptions.toml"
    layout = "products/catalog/backend/facade/contracts.py"
    cases: dict[int, list[dict[str, str | None]]] = {
        4: [
            {left: imports, right: "import products.catalog.backend.aa_tie\n"},
            {left: "\n" + imports},
            {left: imports.replace("import ", "from products.inventory.backend import aa_tie # ", 1)},
        ],
        5: [
            {registry: "TEMPORAL = []\n"},
            {registry: "TEMPORAL = [missing]\n", left: "import products.inventory.backend.missing\n"},
            {preset: policy.replace("through_denied = true", "through_denied = false")},
        ],
        6: [{left: "x=1\n"}, {left: "def broken(\n"}, {left: "x=1\n"}],
        7: [{left: "import products.inventory.backend.facade.api\n"}, {preset: policy + clash}, {preset: policy}],
        8: [
            {ONE_FINDING[0]: ONE_FINDING[1], entry: exception},
            {entry: exception.replace("2027-03-01", "2020-03-01")},
            {entry: exception, layout: None},
        ],
    }

    def check(enabled: bool) -> tuple[int, str, bytes]:
        monkeypatch.setenv("HOGLINT_NO_ANSWER_CACHE", "" if enabled else "1")
        monkeypatch.setenv("HOGLINT_PACK_MEMO", "" if enabled else "off")
        out.unlink(missing_ok=True)
        status, text = hook(repo, "--json-out", str(out))
        return status, text.replace(MEMO_FILL, ""), without_focus(out.read_bytes()) if out.exists() else b""

    def step(edit: dict[str, str | None]) -> tuple[int, str, bytes]:
        for path, body in edit.items():
            if body is None:
                (repo / path).unlink()
            else:
                write(repo, path, body)
        git(repo, "add", "-A")
        expected = check(False)
        assert check(True) == expected
        git(repo, "commit", "-qm", "transition")
        return expected

    seen = [step(edit) for edit in cases[risk]]
    assert len(set(seen)) > 1
    step({"posthog/quiet_leaf.py": "x=1\n"})
    step({"posthog/quiet_leaf.py": "x=2\n"})
    work = latest()
    assert work["edges_judged"] <= 100
    assert work["rule_column_reads"] == 0
    assert work["entities_judged"] <= 4
    assert work["entities_reused"] > 100
    assert work["walk_updates"] <= 4
    assert work["walk_restored"] > 100
    assert work["coverage_hits"] > 0
    assert work["export_fresh_walks"] > 0
    assert work["level_hits"] > 0
    assert work["rule_sources_visited"] <= 4
    assert work["rule_global_rebuilds"] == 0
    assert work["rule_global_comparisons"] == 0
    assert work["rule_full_selection"] == 0
    assert work["rule_label_build_all"] == 0
    assert work["rule_symbol_shards"] > 1
    assert work["rule_label_shards_opened"] == 0
    assert work["rule_paths_decoded"] == 0
    assert work["rule_selected_shards_opened"] < work["rule_symbol_shards"]
    assert work["rule_shard_bytes_written"] <= 65536


def test_offer_absence(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811 - imported fixture
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "private"))
    path = "posthog/api/direct.py"
    folder = "products/catalog/backend/facade/"
    source = "from products.catalog.backend.logic.pricing import price_for"
    write(repo, path, source + "\nprice_for(1)\nprice_for(2)\n")
    offers: list[str] = []
    init = JudgedRows.__init__

    def observe(rows: JudgedRows, ctx: NativeRuleContext, rule: Any, raw: tuple[Any, ...]) -> None:
        init(rows, ctx, rule, raw)
        offers.extend(rows.offer(i) for i in range(len(rows.edges)) if rows.src(i) == "posthog.api.direct")

    monkeypatch.setattr(JudgedRows, "__init__", observe)

    def step(change: dict[str, str]) -> str:
        for where, body in change.items():
            write(repo, where, body)
        git(repo, "add", "-A")
        offers.clear()
        status, message = hook(repo)
        assert status in (0, 1), message
        assert offers
        return " ".join(offers)

    absent = step({})
    git(repo, "commit", "-qm", "direct reader")
    offer = source + " as price_for\n"
    second = step({folder + "z_offer.py": offer})
    first = step({folder + "a_offer.py": offer})
    assert "z_offer.price_for" not in absent
    assert "z_offer.price_for" in second
    assert "a_offer.price_for" in first
    restored = step({folder + "a_offer.py": ""})
    assert "z_offer.price_for" in restored


def test_pinned_rule_root(monkeypatch: pytest.MonkeyPatch) -> None:
    store = MemoryPackStore()

    def open_root() -> RuleImages:
        return RuleImages(store, "engine", False)

    first = open_root()
    first.put("edges", 0, b"one")
    first.put("offers", 0, b"old")
    first.commit()
    pinned = open_root()
    pending = open_root()
    pending.put("edges", 0, b"two")
    pending.put("offers", 0, b"new")
    assert open_root().get("edges", 0) == b"one"
    pending.commit()
    assert pinned.get("offers", 0) == b"old"
    assert open_root().get("offers", 0) == b"new"
    assert open_root().get("edges", 0) == b"two"
    third = open_root()
    third.put("edges", 0, b"three")

    def fail(name: str, data: bytes) -> None:
        raise OSError("no space")

    monkeypatch.setattr(store, "write", fail)
    third.put("offers", 0, b"interrupted")
    third.commit()
    assert open_root().get("edges", 0) == b"two"
    current = open_root()
    store.blobs[current.directory["offers"]["0"]] = b"truncated"
    assert current.get("offers", 0) is None


def test_drop_offer_key(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811 - imported fixture
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "private"))
    path = "products/catalog/backend/facade/z_offer.py"
    source = "from products.catalog.backend.logic.pricing import price_for"
    write(repo, "posthog/api/direct.py", source + "\nprice_for(1)\n")
    write(repo, path, "")
    git(repo, "add", "-A")
    hook(repo)
    git(repo, "commit", "-qm", "absent offer")
    hook(repo)
    write(repo, path, source + " as price_for\n")
    git(repo, "add", "-A")
    emit = NativeRuleContext.changed_keys
    dropped = []

    def omit(ctx: Any) -> list[str]:
        keys = emit(ctx)
        key = "oproducts.catalog.backend.logic.pricing"
        if key in keys:
            keys.remove(key)
            dropped.append(key)
        return keys

    monkeypatch.setattr(NativeRuleContext, "changed_keys", omit)
    code, text = hook(repo)
    assert code == 3
    assert "AssertionError: restored rule rows, covers or conflicts differ" in text
    assert dropped


def test_missing_writer_base(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811 - imported fixture
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "private"))
    token = RuleImage(b"frozen writers", [-7], None).token
    read = RuleImage.page
    damaged = []

    def lost(image: RuleImage, number: int) -> bytes | None:
        data = read(image, number)
        if image.token == token and number < 128 and data:
            damaged.append(number)
            return None
        return data

    def change(n: int) -> dict[str, Any]:
        write(repo, "posthog/quiet_leaf.py", f"x={n}\n")
        git(repo, "add", "-A")
        code, text = hook(repo)
        assert code < 3, text
        git(repo, "commit", "-qm", "leaf")
        return latest()

    change(1)
    hook(repo)
    with monkeypatch.context() as fault:
        fault.setattr(RuleImage, "page", lost)
        full = change(2)
    assert damaged
    assert full["rule_full_selection"] == 1
    assert full["rule_global_comparisons"] > 100
    assert change(3)["rule_full_selection"] == 0


@pytest.mark.parametrize("move", ["add", "delete", "rename", "package", "provider"])
def test_listing_delta(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, move: str) -> None:  # noqa: F811 - imported fixture
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "private"))
    out = tmp_path / "out"
    if move == "provider":
        preset = "tools/hoglint/presets/posthog.toml"
        write(repo, preset, (repo / preset).read_text().replace('group = "package"', 'group = "owners"'))
        config = '\n[providers.codeowners]\nuse = "codeowners"\nfile = "CODEOWNERS"\nsets = ["owners"]\n'
        write(repo, "hoglint.toml", (repo / "hoglint.toml").read_text() + config)
        write(repo, "CODEOWNERS", "* @example/one\n/posthog/ @example/two\n")
        move = "add"
    stem = "posthog/new_namespace/leaf"
    old = stem + ("/__init__.py" if move == "package" else ".py")
    body = "import products.inventory.backend.facade.api\n"
    write(repo, "posthog/subscriber.py", "import posthog.new_namespace.leaf\n")
    if move != "add":
        write(repo, old, body)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "seed listing")

    def check(on: bool) -> tuple[int, str, bytes]:
        monkeypatch.setenv("HOGLINT_NO_ANSWER_CACHE", "" if on else "1")
        out.unlink(missing_ok=True)
        status, text = hook(repo, "--json-out", str(out))
        assert status < 3, text
        return status, text.replace(MEMO_FILL, ""), without_focus(out.read_bytes())

    check(True)
    if move != "add":
        (repo / old).unlink()
    if move != "delete":
        write(repo, stem + ("_other.py" if move == "rename" else ".py"), body)
    git(repo, "add", "-A")
    expected = check(False)
    assert check(True) == expected
    work = latest()
    assert work["relist"]
    assert work["rule_writer_full"] == 0
    assert work["rule_writers_scanned"] <= len(work["executed"]) + 2
    assert work["rule_writer_pages"] <= len(work["executed"]) + 2
    assert work["rule_full_selection"] == 0
    assert work["rule_sources_visited"] <= 8
    assert work["rule_selected_shards_opened"] < work["rule_symbol_shards"]
