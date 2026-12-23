"""A producer parent is never evidence about the commit being compared."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

import orjson
from hoglint.cli import Baselines, RunMemo
from hoglint.core.memo import MEMO_FILL
from hoglint.core.work import observations
from hoglint.ledger.contributions import claims, packages
from hoglint.ledger.obligations import Attribution, attribute, expose
from hoglint.ledger.records import FindingRecord, StoredFindings
from hoglint.ledger.store import SummaryStore
from hoglint.lines import LineReport
from hoglint.native.changes import Observation
from hoglint.plugins import MemoryPackStore
from hoglint.rules.rule_store import RuleImages
from hoglint.source import DirectoryPackStore

from model_repo.recording import compare_rules, drop_focus, latest, without_focus  # noqa: F401 - the fixture
from model_repo.test_hook_lines import (  # noqa: F401
    PRICE_TEST,
    SCOPED_EXCEPTION,
    base,
    counting_evaluations,
    hook,
    repo,
    touch_lines,
)
from model_repo.test_hook_output import ONE_FINDING, SHELF_COUNTS, git, write
from model_repo.test_json_output import compare, projected, reader, run_cli, run_json


def test_output_history(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811 - imported fixture
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    out = tmp_path / "out"
    runs = counting_evaluations(monkeypatch)
    evaluate = Baselines.evaluate
    save = DirectoryPackStore.write
    head_writes = []

    def spy(store: DirectoryPackStore, name: str, data: bytes) -> None:
        if store.root.name == "rules":
            head_writes.append(name)
        save(store, name, data)

    def evaluate_head(baselines: Baselines, *args: Any, **kwargs: Any) -> Any:
        with monkeypatch.context() as during:
            during.setattr(DirectoryPackStore, "write", spy)
            return evaluate(baselines, *args, **kwargs)

    monkeypatch.setattr(Baselines, "evaluate", evaluate_head)
    skipped: list[bool] = []
    history: list[tuple[str, dict[str, Any], list[str]]] = []
    put = SummaryStore.put
    summaries: list[dict[str, Any]] = []

    def inspect(store: SummaryStore, key: Any, summary: Any) -> Any:
        summaries.append(orjson.loads(orjson.dumps(summary.to_sections())))
        return put(store, key, summary)

    monkeypatch.setattr(SummaryStore, "put", inspect)

    def check() -> tuple[int, str, bytes]:
        git(repo, "add", "-A")
        head = (
            subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", "HEAD^{tree}"],
                capture_output=True,
                check=False,
            )
            .stdout.decode()
            .strip()
        )

        def lane(enabled: bool) -> tuple[int, str, bytes]:
            runs.clear()
            summaries.clear()
            monkeypatch.setenv("HOGLINT_NO_ANSWER_CACHE", "" if enabled else "1")
            monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / str(enabled)))
            out.unlink(missing_ok=True)
            status, text = hook(repo, "--json-out", str(out))
            assert status < 3, text
            return status, text.replace(MEMO_FILL, ""), without_focus(out.read_bytes())

        expected = lane(False)
        cold = runs.copy()
        sections = summaries.copy()
        assert lane(True) == expected
        assert runs == cold
        assert summaries == sections
        assert all(tree == head for tree in runs)
        work = latest()
        skipped.append(json.loads(out.read_bytes())["lines"]["head_skipped"])
        history.append((head, work, runs.copy()))
        return expected

    git(repo, "branch", "anchor")
    check()
    git(repo, "switch", "-qc", "feature")
    write(repo, "posthog/feature.py", "x=1\n")
    with monkeypatch.context() as skip:
        skip.setattr(Observation, "observe", lambda *a, **kw: None)
        skip.setattr(SummaryStore, "put", lambda *a, **kw: None)
        check()
    git(repo, "commit", "-qm", "unpublished")
    write(repo, "posthog/feature.py", "x=2\n")
    check()
    assert not runs
    git(repo, "restore", "--staged", "--worktree", "posthog/feature.py")
    write(repo, *ONE_FINDING)
    check()
    assert runs
    assert not head_writes
    check()
    assert not runs
    git(repo, "commit", "-qm", "blocking change")
    git(repo, "switch", "-qc", "other", "anchor")
    write(repo, "posthog/other.py", "x=0\n")
    check()
    git(repo, "commit", "-qm", "other")
    git(repo, "switch", "-q", "feature")
    git(repo, "rebase", "other")
    check()
    git(repo, "switch", "-q", "anchor")
    check()
    git(repo, "mv", SHELF_COUNTS, "products/reports/backend/logic/shelf_totals.py")
    assert "findings moved" in check()[1]
    git(repo, "symbolic-ref", "HEAD", "refs/heads/empty")
    check()
    assert not runs
    assert history[0][1]["tree"] == history[-3][1]["tree"]
    assert history[2][1]["base"] != history[2][0]
    for head, _, evaluations in history:
        assert all(tree == head for tree in evaluations)
    assert skipped[2]
    assert not skipped[3]
    assert history[3][1]["tree"] == history[4][1]["tree"]


def test_output_overlays(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811 - imported fixture
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    out = tmp_path / "out"

    def step() -> tuple[int, str, bytes]:
        git(repo, "add", "-A")

        def lane(enabled: bool) -> tuple[int, str, bytes]:
            monkeypatch.setenv("HOGLINT_NO_ANSWER_CACHE", "" if enabled else "1")
            monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / str(enabled)))
            out.unlink(missing_ok=True)
            status, text = hook(repo, "--json-out", str(out))
            assert status < 3, text
            return status, text.replace(MEMO_FILL, ""), without_focus(out.read_bytes())

        expected = lane(False)
        assert lane(True) == expected
        git(repo, "commit", "-qm", "transition")
        return expected

    write(repo, *ONE_FINDING)
    write(repo, *PRICE_TEST)
    entry = "hoglint.exceptions.toml"
    narrow = SCOPED_EXCEPTION.format(scope="prod")
    wide = narrow.replace(narrow.split("match = ")[1].splitlines()[0], "{}")
    for entries in (narrow, narrow + wide, wide + narrow, wide.replace("2027", "2020")):
        write(repo, entry, "schema = 1\n" + entries)
        step()
    path = "products/legacy/backend/logic/widgets.py"
    body = (repo / path).read_text()
    expr = 'apps.get_model("inventory", "StockItem")'
    assert expr in body
    write(repo, path, body.replace(expr, f"({expr}, {expr})"))
    assert "get-model" in step()[1]
    write(repo, path, body)
    step()
    (repo / "products/catalog/backend/facade/contracts.py").unlink()
    step()
    for i in [1, 2]:
        write(repo, "posthog/quiet_leaf.py", f"x={i}\n")
        step()
    work = latest()
    assert work["output_members_reused"] > 20
    assert work["output_exception_reads"] == 0
    assert work["output_members_changed"] <= 4


def test_projected_then_compare(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811 - imported fixture
    out = tmp_path / "out"
    git(repo, "branch", "base")
    write(repo, *ONE_FINDING)
    touch_lines(repo, "posthog/api/routing.py", (1,))
    config = repo / "hoglint.toml"
    config.write_text(
        config.read_text() + '\n[providers.codeowners]\nuse = "codeowners"\nfile = "CODEOWNERS"\nsets = ["owners"]\n'
    )
    put = SummaryStore.put
    reopened = []

    def record(self, key, summary):
        path = put(self, key, summary)
        if path:
            restored = SummaryStore(self.cache.root).get(key)
            assert restored is not None
            assert orjson.loads(orjson.dumps(restored.to_json())) == orjson.loads(orjson.dumps(summary.to_json()))
            assert restored.with_triples
            assert restored.removals is not None
            reopened.append(key)
        return path

    monkeypatch.setattr(SummaryStore, "put", record)
    for team in ("alpha", "beta"):
        write(repo, "CODEOWNERS", f"*.py @{team}\n")
        git(repo, "add", "-A")
        code, text = hook(repo, "--json-out", str(out))
        assert code == 1, text
        small = drop_focus(json.loads(out.read_bytes()))
        assert any(row["status"] == "advisory" for row in small["findings"])
        assert any("@" + team in row["owners"] for row in small["findings"] if row["blocking"])
        with monkeypatch.context() as fresh:
            fresh.setenv("HOGLINT_NO_ANSWER_CACHE", "1")
            fresh.setenv("XDG_CACHE_HOME", str(tmp_path / team))
            hook(repo, "--json-out", str(tmp_path / "ref"))
            full = json.loads(run_cli(repo, "check", "--index", "--lines", "--json")[1])
        assert reader(full) == reader(small)
        assert projected(full) == small
        assert drop_focus(json.loads(run_cli(repo, "check", "--index", "--lines", "--json")[1])) == full
    assert reopened
    git(repo, "commit", "-qm", "projected")
    written = []
    write_summary = SummaryStore.write

    def inspect(store: SummaryStore, key: Any, summary: Any) -> Path:
        path = write_summary(store, key, summary)
        written.append(orjson.loads(path.read_bytes())["sections"])
        return path

    before = len(observations.get() or [])
    with monkeypatch.context() as plain:
        plain.setattr(SummaryStore, "write", inspect)
        plain.setenv("XDG_CACHE_HOME", str(tmp_path / "comparison"))
        result = run_json(repo, tmp_path / "compare", compare(True))
    assert written
    assert all("line_scope" not in sections for sections in written)
    assert len(observations.get() or []) == before
    assert '"command": "compare"' in result or '"command":"compare"' in result
    write(repo, "posthog/quiet_leaf.py", "x=1\n")
    git(repo, "add", "-A")
    with monkeypatch.context() as guard:

        def refuse(*args: object, **kwargs: object) -> None:
            raise AssertionError("a projected hook cannot scan every row")

        project = LineReport.hook_json
        reads: list[tuple[int, int]] = []

        def observe(report: LineReport) -> dict[str, Any]:
            data = project(report)
            assert report.index is not None
            reads.append((len(report.index.decoded), len(report.debt) + len(data["findings"])))
            return data

        guard.setattr(LineReport, "hook_json", observe)
        guard.setattr(FindingRecord, "from_json", staticmethod(refuse))
        guard.setattr(StoredFindings, "placed", refuse)
        guard.setattr(StoredFindings, "with_status", refuse)
        live = hook(repo, "--json-out", str(out))
        assert live[0] == 0, live
        projected_bytes = out.read_bytes()
        assert hook(repo, "--json-out", str(out)) == live
        assert out.read_bytes() == projected_bytes
    assert reads == [(0, 0), (0, 0)]


def test_policy_exposure_uses_up_inherited_duplicates() -> None:
    key = ("signature", "price", "unresolved")
    changed = ("signature", "price", "other")
    current = {key: ["a", "a", "a", "b"], changed: ["a"]}
    labels = attribute(current, {key: ["a", "c", "d"]})
    assert labels[key, "a"] == [Attribution.INHERITED, Attribution.INTRODUCED, Attribution.AMBIGUOUS]
    result = expose(labels, {key: ["a", "a", "b"]})
    assert result[key, "a"] == [Attribution.INHERITED, Attribution.EXPOSED, Attribution.AMBIGUOUS]
    assert result[key, "b"] == [Attribution.EXPOSED]
    assert result[changed, "a"] == [Attribution.INTRODUCED]


def test_summary_contributors() -> None:
    store = MemoryPackStore()
    pair = ("alpha", "origin")
    images = RuleImages(store, "engine", True)
    assert claims("rule", [pair] * 257, images)[pair] == 257
    assert packages({"alpha.a": "", "alpha.b": ""}, group, images) == {"alpha": ["alpha.a", "alpha.b"]}
    images.commit()
    images = RuleImages(store, "engine", True)
    assert claims("rule", [pair], images)[pair] == 1
    assert packages({"alpha.b": ""}, group, images) == {"alpha": ["alpha.b"]}
    images.commit()
    images = RuleImages(store, "engine", True)
    assert not claims("rule", [], images)
    assert not packages({}, group, images)


def group(module: str) -> str:
    return module.split(".", maxsplit=1)[0]


def test_configured_output_uses_complete_graph(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811 - imported fixture
    config = repo / "hoglint.toml"
    config.write_text(config.read_text() + '\n[outputs.map]\npath = "links.json"\n')
    git(repo, "add", "-A")
    output = repo / "links.json"

    def run(enabled: str) -> tuple[int, str, bytes]:
        output.unlink(missing_ok=True)
        monkeypatch.setenv("HOGLINT_NO_ANSWER_CACHE", "" if enabled == "1" else "1")
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / enabled))
        code, text = hook(repo)
        return code, text.replace(MEMO_FILL, ""), without_focus(output.read_bytes())

    expected = run("0")
    assert expected[2]
    assert run("1") == expected
    # Outputs are written from the full graph on every check, which records nothing.
    assert not observations.get()


def test_summary_group_reads_once(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """A module can appear both in discovery and as the source of a reported edge."""
    from hoglint.ledger import scan  # noqa: PLC0415
    from hoglint.native.labels import NativeLabeler  # noqa: PLC0415

    original = scan.group_triples
    lookup = NativeLabeler.known_text
    counts = []

    def observe(result: Any, graph: Any) -> Any:
        reads = []

        def read(labeler: NativeLabeler, module: str, name: str) -> str | None:
            reads.append((module, name))
            return lookup(labeler, module, name)

        with monkeypatch.context() as patch:
            patch.setattr(NativeLabeler, "known_text", read)
            rows = original(result, graph)
        counts.append((len(reads), len(set(reads))))
        return rows

    monkeypatch.setattr(scan, "group_triples", observe)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "private"))
    assert hook(repo)[0] == 0
    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    assert hook(repo)[0] == 1
    assert len(counts) >= 2
    assert all(total == unique > 0 for total, unique in counts), counts
