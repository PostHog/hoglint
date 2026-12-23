"""An incremental hook must not open the complete consumer graph."""

from __future__ import annotations

import json
import struct
import sqlite3
from array import array
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier, get_ident
from typing import Any

import pytest

from hoglint.cli import Commands, RunMemo
from hoglint.core.harness import ProducerPlan
from hoglint.core.memo import edge_form
from hoglint.ledger.couplings import CouplingScan
from hoglint.ledger.scan import ScanSummary
from hoglint.ledger.store import SummaryStore
from hoglint.native import answer_store, changes, memo_store
from hoglint.native.analysis import NativeAnalysis
from hoglint.native.answer_store import Reader, connect, publish
from hoglint.native.graph import LinkEdges
from hoglint.native.memo_store import MemoStore
from hoglint.native.queries import NativePackQueries
from hoglint.native.rules import NativeRuleContext
from native.require import native_module

from model_repo.harness import copy_tree, stub_site
from model_repo.recording import record_every_check
from model_repo.test_changes import API, SOURCE, USER, change_store, check, plant
from model_repo.test_hook_lines import (  # noqa: F401
    base,
    repo as ledger_repo,
)
from model_repo.test_hook_output import ONE_FINDING, SHELF_COUNTS, git, write


@pytest.mark.parametrize("fail_read", [False, True])
def test_served_module_rename(ledger_repo: Path, monkeypatch: pytest.MonkeyPatch, fail_read: bool) -> None:  # noqa: F811
    repo = ledger_repo
    check(repo, monkeypatch, oracle=False)
    # The rename alone is explained by growth keys. An unrelated new finding
    # requires checking the moved lines against witnesses from clean writers.
    git(repo, "mv", SHELF_COUNTS, "products/reports/backend/logic/shelf_totals.py")
    write(repo, *ONE_FINDING)
    if fail_read:
        counts = CouplingScan.counts
        opened: list[changes.Capture] = []
        run_capture = Commands.run_capture

        def keep(capture: changes.Capture | None, baseline: Any) -> changes.Capture | None:
            found = run_capture(capture, baseline)
            # A first run's capture publishes; a hand-off's reader does not.
            if found is not None and found.publish:
                opened.append(found)
            return found

        def close_before_read(scan: CouplingScan) -> Any:
            if scan.scope and opened:
                opened[-1].close_candidates()
            return counts(scan)

        monkeypatch.setattr(Commands, "run_capture", staticmethod(keep))
        monkeypatch.setattr(CouplingScan, "counts", close_before_read)
    work = check(repo, monkeypatch, oracle=False)
    assert work["full_path"] == ("repair" if fail_read else "candidates")
    if fail_read:
        assert "candidate reader closed" in work["fallback"]
    report = json.loads((repo.parent / "report.json").read_bytes())
    assert report["counts"]["moved"] > 0
    assert report["counts"]["new"] > 0


@pytest.mark.parametrize(("writer", "reader"), [("1", "4"), ("4", "1")])
def test_cold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writer: str, reader: str) -> None:
    native_module()
    repo = tmp_path / "repo"
    with stub_site():
        copy_tree(repo)
        plant(repo)
        monkeypatch.setenv("HOGLINT_THREADS", writer)
        compressed: list[bytes] = []
        workers: set[int] = set()
        probes: list[str] = []
        incoming = answer_store.incoming

        def watch(db: Any, *args: Any) -> int:
            def observe(sql: str) -> None:
                if "SELECT digest FROM refs WHERE digest IN" in sql:
                    probes.append(sql)

            db.set_trace_callback(observe)
            try:
                return incoming(db, *args)
            finally:
                db.set_trace_callback(None)

        monkeypatch.setattr(answer_store, "incoming", watch)
        store = answer_store.stored_body

        def track(body: bytes) -> bytes:
            if len(body) > 256 and not body.startswith(b"HLZ4"):
                workers.add(get_ident())
                compressed.append(body)
            return store(body)

        monkeypatch.setattr(answer_store, "stored_body", track)
        cold = check(repo, monkeypatch, oracle=False)
        assert cold["restored_rule_edges"] == 0
        assert cold["full_path"] == "cold"
        assert cold["streamed_objects"] == cold["objects_written"] > 0
        assert (len(probes), get_ident() in workers) == (0, writer == "1")
        assert compressed
        assert len(compressed) == len(set(compressed))
        assert cold["summary_edge_walks"] > 0
        assert 0 < cold["trace_sorts"] <= cold["rule_writers_scanned"]
        assert 0 < cold["posting_lookups"] < cold["posting_rows"]
        assert cold["rule_core_stamps"] == 0
        # The producer and every selected source share one snapshot.
        assert cold["rule_label_key_hits"] > 0
        assert cold["walk_updates"] > 0
        assert cold["walk_source_names"] <= cold["rule_sources_visited"]
        write(repo, USER, "from posthog.target import A\nvalue = A()\n")
        monkeypatch.setenv("HOGLINT_THREADS", reader)
        warm = check(repo, monkeypatch, oracle=False)
        assert warm["full_path"] == "candidates"
        assert warm["rule_core_stamps"] > 0
        assert warm["rule_key_changes.c"] > 0


@pytest.mark.parametrize("missing_key", ["shard/5/posthog.target", "views/7", "query/7", "limits", "headers"])
def test_missing_shard_repairs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing_key: str) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    with stub_site():
        copy_tree(repo)
        plant(repo)
        write(repo, USER, "from posthog.target import " + ", ".join(f"symbol{i}" for i in range(2100)) + "\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "wide readers")
        check(repo, monkeypatch, oracle=False)
        get = Reader.get
        hits = []

        def missing(self: Reader, key: str) -> bytes | None:
            if key == missing_key:
                hits.append(key)
                return None
            return get(self, key)

        monkeypatch.setattr(Reader, "get", missing)
        write(repo, "posthog/target.py", "symbol42=1\n")
        result = check(repo, monkeypatch, oracle=False)
        assert hits
        assert result["full_path"] == "repair"


def test_worktree_publications(tmp_path: Path) -> None:
    native = native_module()
    path = tmp_path / "store"
    repo = tmp_path / "repo"
    other = tmp_path / "other"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "-c", "user.name=model", "-c", "user.email=model@example.org", "commit", "-qm", "base", "--allow-empty")
    git(repo, "worktree", "add", "--detach", str(other), "HEAD")

    def parts(value: str) -> Any:
        return native.Sections({"rows/a": value.encode(), "state/b": value.encode()})

    with connect(path) as db:
        publish(db, "seed", parts("before"), str(repo))
    start = Barrier(2, timeout=10)

    def commit(root: Path) -> None:
        with connect(path) as db:
            start.wait()
            publish(db, root.name, parts(root.name), str(root))

    with connect(path) as db, ThreadPoolExecutor(2) as pool:
        db.execute("BEGIN")
        before = Reader(db, "seed")
        list(pool.map(commit, (repo, other)))
        assert before.get("state/b") == before.get("rows/a") == b"before"
        db.rollback()
        for root in (repo, other):
            reader = Reader(db, root.name)
            assert reader.get("state/b") == reader.get("rows/a") == root.name.encode()


def test_summary_delta(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    with stub_site():
        copy_tree(repo)
        plant(repo)
        check(repo, monkeypatch)
        write(repo, SOURCE, (repo / SOURCE).read_text() + "\nconstant=3\n")
        warm = check(repo, monkeypatch)
        assert not warm.get("fallback")
        assert warm["summary_edge_walks"] == 0
        assert warm["summary_rendered"] == 0
        assert warm["summary_raw_hits"] > 0


@pytest.mark.parametrize("inspect_addresses", [False, True])
def test_metadata_only_views(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inspect_addresses: bool) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    with stub_site():
        copy_tree(repo)
        plant(repo)
        check(repo, monkeypatch, oracle=False)
        seen = []
        attach = changes.open_candidates
        opened = []
        get = Reader.get

        def track(reader: Reader, key: str) -> bytes | None:
            if key.startswith(("rows/", "state/")):
                opened.append(key)
            return get(reader, key)

        def after_views(active: Any, reader: Reader, link: Any, work: dict[str, Any]) -> None:
            assert not opened
            assert link.sparse_consumers()
            assert link.view_counts()[0] > 0
            assert not hasattr(link, "attach_rows")
            assert not hasattr(link, "attach_outputs")
            seen.append(work["reused"])
            attach(active, reader, link, work)
            if not inspect_addresses:
                return
            # The compact import witness must return the same site as
            # the full row even after an unrelated writer shifts ids.
            address = ("core", "declarations", "products/catalog/backend/facade/alias_listed.py", 2)
            index = next(i for i, (key, _) in enumerate(link.addressed_edges()) if key == address)
            dense, keyed = link.witness_rows(struct.pack("II", index, index | (1 << 31)))
            assert dense == keyed
            assert keyed[:4] == ("rebind", address[2], 4, 0)

        monkeypatch.setattr(Reader, "get", track)
        monkeypatch.setattr(changes, "open_candidates", after_views)
        write(repo, SOURCE, (repo / SOURCE).read_text() + "\nconstant=3\n")
        warm = check(repo, monkeypatch, oracle=False)
        assert not warm.get("fallback")
        assert seen == [warm["reused"]]
        assert warm["full_path"] == "candidates"
        assert warm["summary_edge_walks"] == 0
        assert warm["relation_row_scan"] == 0
        if not inspect_addresses:
            assert warm["candidate_owners"] < warm["reused"]
            assert warm["candidate_reads"] < warm["candidate_count"]
        assert not opened
        assert seen[0] > 0


def test_projected_pack_queries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    with stub_site():
        copy_tree(repo)
        plant(repo)
        check(repo, monkeypatch, oracle=False)
        probes: dict[str, tuple[Any, list[Any]]] = {}
        checked = []
        original = changes.open_candidates
        by_target = NativePackQueries.edges_to
        by_surface = NativePackQueries.edges_spelled

        def targets(q: Any, kind: str, names: Any) -> list[Any]:
            rows = by_target(q, kind, names)
            if kind in ("import", "decorate"):
                probes.setdefault(kind, ([(x.module, x.symbol) for x in names], list(map(edge_form, rows))))
            return rows

        def spelled(q: Any, kind: str, names: Any) -> list[Any]:
            rows = by_surface(q, kind, names)
            if kind == "dotted-path":
                probes.setdefault(kind, (list(names), list(map(edge_form, rows))))
            return rows

        def check_postings(active: Any, reader: Reader, link: Any, work: dict[str, Any]) -> None:
            # Off ran first. Ask the same questions before any legacy
            # rows are available, including the complete refinement site.
            assert {k: len(v[1]) for k, v in probes.items()} == {"decorate": 9, "import": 13, "dotted-path": 21}
            original(active, reader, link, work)
            made = LinkEdges(link)
            result = {}
            for kind, (names, _) in probes.items():
                ids = link.ids_spelled(kind, names) if kind == "dotted-path" else link.ids_to(kind, names)
                result[kind] = [edge_form(e) for e in made.get(array("I", ids))]
            checked.append({k: len(v) for k, v in result.items()})
            assert result == {k: v[1] for k, v in probes.items()}, checked

        monkeypatch.setattr(NativePackQueries, "edges_to", targets)
        monkeypatch.setattr(NativePackQueries, "edges_spelled", spelled)
        monkeypatch.setattr(changes, "open_candidates", check_postings)
        write(repo, SOURCE, (repo / SOURCE).read_text() + "\nconstant=3\n")
        warm = check(repo, monkeypatch, oracle=False)
        assert not warm.get("fallback")
        assert checked == [{"decorate": 9, "import": 13, "dotted-path": 21}]


def test_missing_candidate_repairs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    with stub_site():
        copy_tree(repo)
        plant(repo)
        check(repo, monkeypatch, oracle=False)
        db_path = change_store(tmp_path)
        with connect(db_path) as db:
            identity = db.execute("SELECT identity FROM roots ORDER BY id DESC LIMIT 1").fetchone()[0]
            key = "candidate/products/legacy/backend/facade/queries.py"
            data = Reader(db, identity).get(key)
            assert data
            db.execute("DELETE FROM objects WHERE body=?", (data,))
            assert db.execute("SELECT changes()").fetchone()[0] > 0
            db.commit()
        write(repo, SOURCE, (repo / SOURCE).read_text() + "\nconstant=3\n")
        warm = check(repo, monkeypatch, oracle=False)
        assert warm["full_path"] == "repair"
        assert "candidate" in warm["fallback"]


def test_candidate_model_and_rejected_reference(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A label changes on an existing destination, without touching its caller."""
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    owner = "products/catalog/backend/models.py"
    caller = "products/catalog/backend/facade/candidate.py"
    witness = "from products.catalog.backend.models import Later\ndef save():\n    Later.objects.update(x=1)\n"
    seen = []
    put = SummaryStore.put

    def capture(self: SummaryStore, key: Any, summary: ScanSummary) -> Any:
        seen.append(
            [
                row
                for row in summary.findings.rows
                if row[0] in ("candidate-label", "facade-no-state") and any(w[1] == caller for w in row[4])
            ]
        )
        return put(self, key, summary)

    monkeypatch.setattr(SummaryStore, "put", capture)
    with stub_site():
        copy_tree(repo)
        policy = "tools/hoglint/presets/posthog.toml"
        write(
            repo,
            policy,
            (repo / policy).read_text()
            + """
[rules.candidate-label]
primitive = "edge"
doc = "The destination is a model."
kinds = ["reference"]
from = "src.module == 'products.catalog.backend.facade.candidate'"
deny = "dst.kind == 'model'"
identity = "module-symbol"
growth_key = ["dst.symbol", "src.module"]
""",
        )
        original = (repo / owner).read_text()
        write(repo, caller, witness)
        write(repo, owner, original + "\nclass Later: pass\n")
        plant(repo)
        for i, base in enumerate(["", "(models.Model)", ""]):
            write(repo, owner, original + f"\nclass Later{base}: pass\n")
            seen.clear()
            work = check(repo, monkeypatch, oracle=False)
            assert seen[-1] == seen[-2]
            assert {r[0] for r in seen[-1]} == ({"candidate-label", "facade-no-state"} if base else set())
            assert (repo / caller).read_text() == witness
            if i:
                assert "fallback" not in work
                assert work["full_path"] == "candidates"
                git(repo, "commit", "-qm", "change target kind")


def test_shifted_candidate_witnesses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    with stub_site():
        copy_tree(repo)
        plant(repo)
        seen = []
        put = SummaryStore.put

        def capture(self: SummaryStore, key: Any, summary: ScanSummary) -> Any:
            seen.append(
                [
                    row
                    for row in summary.findings.rows
                    if row[0] == "facade-signature" and any(w[1] == API for w in row[4])
                ]
            )
            return put(self, key, summary)

        monkeypatch.setattr(SummaryStore, "put", capture)
        check(repo, monkeypatch, oracle=False)
        prior = seen[-1]
        assert prior
        write(repo, API, "\n" + (repo / API).read_text())
        warm = check(repo, monkeypatch, oracle=False)
        assert not warm.get("fallback")
        assert seen[-1] == seen[-2]

        def lines(rows: Any) -> list[int]:
            return [w[2] for row in rows for w in row[4] if w[1] == API]

        assert lines(seen[-1]) == [i + 1 for i in lines(prior)]


def test_many_pack_queries_share_one_reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    with stub_site():
        copy_tree(repo)
        plant(repo)
        # New calls in many writers. Their external imports and reexports
        # can demand further facts one at a time during consumer evaluation.
        for i in range(32):
            write(repo, f"posthog/test_delta_{i}.py", f"from posthog.backing_{i} import work\n")
            write(repo, f"posthog/backing_{i}.py", "def work(): pass\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "backing files")
        check(repo, monkeypatch, oracle=False)
        for i in range(32):
            write(repo, f"posthog/test_delta_{i}.py", f"from posthog.backing_{i} import work\nwork()\n")
        result = check(repo, monkeypatch, oracle=False)
        assert not result.get("fallback")
        assert result["consumer_facts"] > 1
        assert result["sparse_db_opens"] == 1


def test_a_damaged_record_that_a_sparse_link_reads_is_stored_anew(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The binary facts of each file stay whole, so every later link would take them from the cache
    and extract the damaged record from git again."""
    native_module()
    repo = tmp_path / "repo"
    with stub_site():
        copy_tree(repo)
        plant(repo)
        for i in range(4):
            write(repo, f"posthog/test_delta_{i}.py", f"from posthog.backing_{i} import work\n")
            write(repo, f"posthog/backing_{i}.py", "def work(): pass\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "backing files")
        check(repo, monkeypatch, oracle=False)
        [database] = (tmp_path / "cache1" / "hoglint" / "facts").rglob("*.sqlite")
        with closing(sqlite3.connect(database)) as facts, facts:
            damaged = facts.execute("UPDATE records SET json=zeroblob(64)").rowcount
        for i in range(4):
            write(repo, f"posthog/test_delta_{i}.py", f"from posthog.backing_{i} import work\nwork()\n")
        result = check(repo, monkeypatch, oracle=False)
        assert not result.get("fallback")
        with closing(sqlite3.connect(database)) as facts:
            (left,) = facts.execute("SELECT count(*) FROM records WHERE json=zeroblob(64)").fetchone()
        assert damaged - left >= result["consumer_facts"] > 0


@pytest.mark.parametrize("step", ["uses", "installs"])
def test_quiet_pack_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str) -> None:

    native_module()
    repo = tmp_path / "repo"
    with stub_site():
        copy_tree(repo)
        for i in range(12):
            write(
                repo,
                f"posthog/consumer_{i}.py",
                "from django.db.models.signals import post_save\ndef callback(**kw):\n    import os\npost_save.connect(callback)\n",
            )
        plant(repo)
        check(repo, monkeypatch, oracle=False)
        previous = ProducerPlan.run_one
        observed = []

        def track(self: Any, producer: Any, sink: Any, *args: Any, **kwargs: Any) -> Any:
            link = sink.graph.link
            before = link.candidate_counts(), link.consumer_reads()
            result = previous(self, producer, sink, *args, **kwargs)
            if link.sparse_consumers() and producer.name == f"django.{step}@1":
                observed.append((link.candidate_counts()[2] - before[0][2], link.consumer_reads()[3] - before[1][3]))
            return result

        monkeypatch.setattr(ProducerPlan, "run_one", track)
        write(repo, SOURCE, (repo / SOURCE).read_text() + "\nconstant=3\n")
        warm = check(repo, monkeypatch, oracle=False)
        assert not warm.get("fallback")
        assert len(observed) == 1
        opened, records = observed[0]
        if step == "uses":
            assert opened == 0
            assert warm["use_site_hits"] > 0
        else:
            assert records <= 1


def test_relist_only_visits_subscribed_triples(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    native_module()
    repo = tmp_path / "repo"
    with stub_site():
        copy_tree(repo)
        # A reference to a symbol wins its new longest prefix after
        # listing an otherwise empty module of the same dotted name.
        name = "products/catalog/backend/added.py"
        write(repo, "products/catalog/backend/__init__.py", "class added: pass\n")
        write(repo, "products/shelf/backend/watch.py", "from products.catalog.backend import added\nitem = added()\n")
        plant(repo)
        check(repo, monkeypatch)
        for addition in (True, False):
            if addition:
                write(repo, name, "# new prefix\n")
            else:
                (repo / name).unlink()
            warm = check(repo, monkeypatch)
            assert not warm.get("fallback")
            assert warm["relist"]
            assert warm["summary_triple_rebuild"] == 0
            assert warm["summary_edge_walks"] < 100
            git(repo, "commit", "-qm", "change prefix")


def test_restored_import_judgments_do_not_reopen_positive_uses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    with stub_site():
        copy_tree(repo)
        plant(repo)
        for i in range(8):
            write(
                repo,
                f"posthog/runfile{i}.py",
                "from posthog.target import A\n" + "".join(f"a{j} = A.x{j}a\n" for j in range(150)),
            )
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "unresolved uses")
        check(repo, monkeypatch, oracle=False)
        reads = []
        prepare = NativeRuleContext.prepare

        def count_reads(self: NativeRuleContext, specs: Any) -> None:
            link = self.native.native.link
            before = link.candidate_counts()
            prepare(self, specs)
            if before[0]:
                reads.append(link.candidate_counts()[1] - before[1])

        monkeypatch.setattr(NativeRuleContext, "prepare", count_reads)
        write(repo, USER, "from posthog.target import name\nname()\n")
        work = check(repo, monkeypatch, oracle=False)
        assert work["restored_rule_edges"] > 1000
        assert reads
        assert sum(reads) < 150, reads


def test_same_day_pack_hits_leave_latest_state_clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    day = memo_store.today()
    monkeypatch.setattr(memo_store, "today", lambda: day)
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    with stub_site():
        copy_tree(repo)
        plant(repo)
        check(repo, monkeypatch, oracle=False)
        save = MemoStore.save
        writes = []

        def track(self: MemoStore, steps: Any) -> None:
            db = self.connect()
            assert db is not None
            before = db.total_changes
            save(self, steps)
            if steps and all(step.manifest is None for step in steps):
                writes.append(db.total_changes - before)

        monkeypatch.setattr(MemoStore, "save", track)
        check(repo, monkeypatch, oracle=False)
        assert writes
        assert sum(writes) == 0
        day += 1
        check(repo, monkeypatch, oracle=False)
        assert sum(writes) > 0


def test_cycle_address_repair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    folder = "products/catalog/backend/"
    first = folder + "aaa_first.py"
    second = folder + "aaa_second.py"
    target = "products/inventory/backend/aaa_back.py"
    edge = "import products.inventory.backend.aaa_back\n"
    writes: list[Any] = []
    put = SummaryStore.put

    def capture(self: SummaryStore, key: Any, summary: ScanSummary) -> Any:
        writes.append(
            [
                r
                for r in summary.findings.rows
                if r[0] == "no-new-package-cycles" and any(w[1] in (first, second) for w in r[4])
            ]
        )
        return put(self, key, summary)

    monkeypatch.setattr(SummaryStore, "put", capture)
    with stub_site():
        copy_tree(repo)
        write(repo, first, edge)
        write(repo, second, edge)
        write(repo, target, "import products.catalog.backend.aaa_second\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "cycle")
        check(repo, monkeypatch)
        assert any(writes)

        def step() -> list[Any]:
            writes.clear()
            work = check(repo, monkeypatch)
            assert "fallback" not in work
            selected = [rows for rows in writes if rows]
            assert len(selected) >= 2
            assert selected[-1] == selected[-2]
            git(repo, "commit", "-qm", "shift")
            return selected[-1]

        write(repo, "aaa_order.py", "import os\n")
        before = step()
        assert any(w[1] == first for r in before for w in r[4])
        (repo / first).unlink()
        write(repo, second, "\n" + edge)
        after = step()
        assert any(w[1] == second and w[2] == 2 for r in after for w in r[4])
        assert all(w[1] != first for r in after for w in r[4])
        prepared = NativeRuleContext.prepare
        repaired = []

        def corrupt(ctx: Any, specs: Any) -> None:
            prepared(ctx, specs)
            if not ctx.verify:
                return
            indices = [ctx.plan.index[spec.id] for spec in specs]
            fresh, _ = ctx.cold.prepare(indices, b"", lambda _: None)
            pages = dict(fresh.chunks())
            if not pages:
                return
            damaged = []

            def read(number: int) -> bytes:
                if number < 128:
                    damaged.append(number)
                    return pages[number][:1]
                return pages[number]

            fixed, _ = ctx.cold.prepare(indices, pages[256], read)
            assert damaged
            truth, _ = ctx.evaluator.prepare(indices)
            repaired.append(fixed.address_stats()[2] and fixed.same(truth))

        monkeypatch.setattr(NativeRuleContext, "prepare", corrupt)
        write(repo, second, "\n\n" + edge)
        step()
        assert repaired
        assert all(repaired)


def test_first_export_trail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:

    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    trails: list[list[str]] = []
    original = NativeRuleContext.run_rule

    def capture(ctx: Any, call: Any, rule: Any, *args: Any) -> Any:
        result = original(ctx, call, rule, *args)
        if call.__name__ == "export":
            trails.extend(
                [s.rsplit(".", 1)[-1] for s in row[4]]
                for row in result
                if row[2].endswith(".diamond") and row[1].endswith(".CatalogEntry")
            )
        return result

    monkeypatch.setattr(NativeRuleContext, "run_rule", capture)
    with stub_site():
        copy_tree(repo)
        directory = "products/catalog/backend/"
        write(
            repo,
            directory + "logic/diamond.py",
            "import dataclasses\nfrom products.catalog.backend.models import CatalogEntry\n"
            "@dataclasses.dataclass(frozen=True)\nclass Shared:\n    entry: CatalogEntry\n"
            "@dataclasses.dataclass(frozen=True)\nclass Left:\n    inner: Shared\n"
            "@dataclasses.dataclass(frozen=True)\nclass Right:\n    inner: Shared\n",
        )
        for a, b in [("Left", "Right"), ("Right", "Left")]:
            write(
                repo,
                directory + "facade/diamond.py",
                f"from products.catalog.backend.logic.diamond import {a}\nfrom products.catalog.backend.logic.diamond import {b}\n__all__=['{a}','{b}']\n",
            )
            git(repo, "add", "-A")
            trails.clear()
            check(repo, monkeypatch)
            assert trails == [[a, "Shared", "CatalogEntry"]] * 2
            git(repo, "commit", "-qm", "advance")


@pytest.mark.parametrize("selection", [True, False])
def test_reach_input_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selection: bool) -> None:
    """The same import starts qualifying, or starts violating, when only its target changes."""
    native_module()
    repo = tmp_path / "repo"
    monkeypatch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    outcomes: list[bool] = []
    reach = NativeRuleContext.reach_found

    def capture(ctx: Any, rule: Any) -> Any:
        rows = reach(ctx, rule)
        if rule.spec.id == "contracts-no-django":
            outcomes.append(bool(rows))
        return rows

    monkeypatch.setattr(NativeRuleContext, "reach_found", capture)
    with stub_site():
        copy_tree(repo)
        preset = repo / "tools/hoglint/presets/posthog.toml"
        field = "select" if selection else "deny"
        extra = "\ndeny = \"dst.module == 'posthog.choice'\"" if selection else ""
        preset.write_text(
            preset.read_text().replace(
                """from          = "src.zone == 'contracts'"
deny          = "dst.external == 'django'" """.rstrip(),
                f"""from = "src.module == 'posthog.asker'"
{field} = "dst.decl == 'class'"{extra}""",
            )
        )
        write(repo, "posthog/asker.py", "from posthog.choice import Item\n")
        for i, body in enumerate(("def Item(): pass\n", "def Item(): pass\n# note\n", "class Item: pass\n")):
            write(repo, "posthog/choice.py", body)
            git(repo, "add", "-A")
            outcomes.clear()
            check(repo, monkeypatch)
            assert outcomes == [i == 2, i == 2]
            git(repo, "commit", "-qm", "advance")


def test_lazy_read_failure_repairs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    link = native_module().Link
    original = link.check_consumers
    failures = []

    def fail_once(instance: Any) -> None:
        if instance.sparse_consumers() and not failures:
            failures.append(True)
            raise ValueError("lazy read failed")
        original(instance)

    repo = tmp_path / "repo"
    with stub_site():
        copy_tree(repo)
        plant(repo)
        check(repo, monkeypatch, oracle=False)
        monkeypatch.setattr(link, "check_consumers", fail_once)
        write(repo, USER, "from posthog.target import A\nvalue = A()\n")
        work = check(repo, monkeypatch, oracle=False)
        assert failures
        assert work["full_path"] == "repair"
        assert "lazy read failed" in work["fallback"]


def test_pack_counts_only_for_observers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Computing the answer needs the publication state, never the pack diagnostics."""
    from model_repo.test_hook_lines import hook  # noqa: PLC0415

    native_module()
    repo = tmp_path / "repo"
    work = []
    record_every_check(monkeypatch)
    monkeypatch.setattr(NativeAnalysis, "PARTIAL", True)
    observe = changes.Observation.observe

    def capture(self: Any, link: Any, state: dict[str, Any], oracle: bool) -> None:
        work.append(state)
        observe(self, link, state, oracle)

    monkeypatch.setattr(changes.Observation, "observe", capture)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    with stub_site():
        copy_tree(repo)
        plant(repo)
        assert hook(repo)[0] < 3
        write(repo, USER, "from posthog.target import name\n")
        git(repo, "add", "-A")
        assert hook(repo)[0] < 3
    assert work[-1]["full_path"] == "candidates"
    assert not [len(row["scope_steps"]) for row in work if "scope_steps" in row]
