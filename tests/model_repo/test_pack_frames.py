"""Differential checks of the ordered pack stream on a real model tree."""

from __future__ import annotations

import json
import sqlite3
from array import array
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from hoglint.cli import RunMemo
from hoglint.core.harness import ProducerPlan
from hoglint.core.memo import MEMO_FILL, ItemRun, StepMemo, Tracer, part_of
from hoglint.core.subscriptions import Subscription
from hoglint.core.work import observations
from hoglint.native.analysis import NativeAnalysis
from hoglint.native.build import NativeRecord
from hoglint.native.discovery import Discovery
from hoglint.native.graph import NativeSink
from hoglint.native.queries import NativePackQueries
from hoglint.native.source import NativeGraphSource
from hoglint.packs.posthog.drives import DriveFiles
from hoglint.plugins import StagedRefinements
from native.require import native_module

from model_repo.harness import copy_tree, stub_site
from model_repo.recording import record_every_check, without_focus
from model_repo.test_hook_lines import hook
from model_repo.test_hook_output import git, write


class PackCounts:
    """Observe actual reads and folds only inside the model comparison."""

    def __init__(self, patch: pytest.MonkeyPatch) -> None:
        self.steps: dict[str, dict[str, int]] = {}
        self.files: set[int] = set()
        row: dict[str, int] = {}
        loaded: set[int] = set()
        outputs = ProducerPlan.outputs
        load = NativeRecord.load
        compute = ItemRun.run
        changes = Subscription.changes
        apply = Subscription.apply
        update = Discovery.update
        current = Tracer.current
        seeds = DriveFiles.seed_paths
        discover = NativePackQueries.discover
        after_packs = NativeGraphSource.after_packs

        def add(key: str, amount: int = 1) -> None:
            row[key] = row.get(key, 0) + amount

        def step(item: Any, memo: Any) -> Any:
            nonlocal row, loaded
            row = {"items": 0}
            loaded = set()
            self.steps[item.name] = row
            try:
                return outputs(item, memo)
            finally:
                row["facts"] = len(loaded)

        def read(record: NativeRecord, key: str) -> Any:
            self.files.add(record.file)
            loaded.add(record.file)
            return load(record, key)

        def run(item: ItemRun, key: str) -> Any:
            add("items")
            return compute(item, key)

        def select(sub: Subscription, keys: list[str]) -> set[str]:
            dirty = changes(sub, keys)
            add("memo_entries", len(dirty))
            add("reused", len(set(keys) - dirty))
            return dirty

        def claims(sub: Subscription, item: Any, keys: list[str], kept: dict[str, Any]) -> Any:
            add("claim_visits", len(kept) if getattr(item.items, "sparse_claims", False) else len(keys))
            return apply(sub, item, keys, kept)

        def owners(index: Discovery, rows: list[Any], cold: bool) -> None:
            add("discovery_owners", len(rows))
            add("whole_discovery", int(cold))
            update(index, rows, cold)

        def query(tracer: Tracer, kind: str, key: str) -> Any:
            add("memo_queries")
            add("import_checks", int(kind == "importing"))
            return current(tracer, kind, key)

        def paths(files: DriveFiles, key: str) -> Any:
            add("whole_discovery")
            return seeds(files, key)

        def lookup(queries: NativePackQueries, *args: Any) -> Any:
            found = discover(queries, *args)
            add("whole_discovery", int(found is None))
            return found

        def symbol_hooks(active: Any, build: Any, graph: Any) -> None:
            # A first run's pack symbol hooks read the build after the last step, with no pack
            # memo: what they read is no step's cost, and would land on the last step's row.
            nonlocal row
            kept_row, kept_files = row, self.files
            row, self.files = {}, set()
            try:
                after_packs(active, build, graph)
            finally:
                row, self.files = kept_row, kept_files

        patch.setattr(ProducerPlan, "outputs", staticmethod(step))
        patch.setattr(NativeRecord, "load", read)
        patch.setattr(ItemRun, "run", run)
        patch.setattr(Subscription, "changes", select)
        patch.setattr(Subscription, "apply", claims)
        patch.setattr(Discovery, "update", owners)
        patch.setattr(Tracer, "current", query)
        patch.setattr(DriveFiles, "seed_paths", paths)
        patch.setattr(NativePackQueries, "discover", lookup)
        patch.setattr(NativeGraphSource, "after_packs", staticmethod(symbol_hooks))


class History:
    def __init__(self, base: Path, patch: pytest.MonkeyPatch):
        self.repo = base / "repo"
        self.base = base
        self.counts = PackCounts(patch)
        self.patch = patch
        native_module()
        copy_tree(self.repo)
        patch.setattr(RunMemo, "lookup", lambda *a, **kw: None)
        self.frames: list[Any] = []
        applied = ProducerPlan.applied
        keyed = ItemRun.keyed_outputs

        def apply(output: Any, sink: Any) -> Any:
            notes = [
                sink.graph.link.staged_columns(n.staged) if isinstance(n, StagedRefinements) else n
                for n in output.notes
            ]
            actual = applied(output, sink)
            self.frames.append(
                (actual.producer, notes, actual.items, list(actual.edges), actual.refinements, actual.failure)
            )
            return actual

        def items(run: Any) -> Any:
            take = run.items.take
            keys = run.items.keys

            def membership() -> list[str]:
                current = list(keys())
                self.frames.append((type(run.items).__name__, "members", current))
                return current

            def record(key: str, data: Any) -> None:
                self.frames.append((type(run.items).__name__, key, json.loads(json.dumps(data))))
                take(key, data)

            run.items.take = record
            run.items.keys = membership
            try:
                return keyed(run)
            finally:
                run.items.take = take
                run.items.keys = keys

        patch.setattr(ProducerPlan, "applied", staticmethod(apply))
        patch.setattr(ItemRun, "keyed_outputs", items)

    def step(self, changes: dict[str, str]) -> dict[str, Any]:
        for path, body in changes.items():
            (self.repo / path).parent.mkdir(exist_ok=True, parents=True)
            write(self.repo, path, body)
        git(self.repo, "add", "-A")

        def run(on: bool) -> tuple[Any, ...]:
            self.frames = []
            self.counts.files.clear()
            self.counts.steps = {}
            record_every_check(self.patch)
            self.patch.setattr(NativeAnalysis, "PARTIAL", True)
            self.patch.setenv("HOGLINT_NO_ANSWER_CACHE", "" if on else "1")
            self.patch.setenv("HOGLINT_PACK_MEMO", "" if on else "off")
            self.patch.setenv("XDG_CACHE_HOME", str(self.base / ("warm" if on else "cold")))
            result = hook(self.repo, "--json-out", str(self.base / "out"))
            return (
                self.frames,
                (result[0], result[1].replace(MEMO_FILL, "")),
                without_focus((self.base / "out").read_bytes()),
            )

        cold = run(False)
        logs: list[dict[str, Any]] = []
        token = observations.set(logs)
        try:
            warm = run(True)
        finally:
            observations.reset(token)
        assert cold[0], cold[1]
        for a, b in zip(cold[0], warm[0], strict=True):
            assert a == b
        assert cold[1:] == warm[1:]
        work = logs[-1]
        git(self.repo, "commit", "-qm", "step")
        self.work = work
        work["consumer_facts"] = len(self.counts.files)
        return self.counts.steps


def bound(steps: dict[str, Any], name: str, items: int, facts: int) -> None:
    row = steps["django." + name + "@1"]
    assert row["items"] <= items, (name, row)
    assert row["facts"] <= facts, (name, row)


def test_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with stub_site():
        h = History(tmp_path, monkeypatch)
        parent = "posthog/parent.py"
        child = "posthog/kid.py"
        model = "from django.db import models\nclass Parent(models.Model):\n    class Meta:\n        abstract = True\n"
        kid = "from posthog.parent import Parent\nclass Kid(Parent): pass\n"
        h.step({parent: model, child: kid, "posthog/elsewhere.py": "v=1\n"})
        steps = h.step({"posthog/elsewhere.py": "v=2\n"})
        for name in ("apps", "models", "migrations", "symbols"):
            bound(steps, name, 0, 0)
        shifted = h.step({parent: "\n" + model})
        bound(shifted, "models", 2, 3)
        bound(shifted, "symbols", 0, 0)
        h.step({parent: model.replace("True", "False")})
        added = h.step({"posthog/other_kid.py": kid})
        bound(added, "migrations", 0, 0)
        bound(added, "apps", 0, 0)
        h.step(
            {
                child: "",
                parent: "",
                "posthog/moved.py": model,
                "posthog/other_kid.py": kid.replace("posthog.parent", "posthog.moved"),
            }
        )
        settings = "posthog/settings/web.py"
        h.step({settings: (h.repo / settings).read_text() + "\nINSTALLED_APPS.append('posthog.more')\n"})
        h.step(
            {
                "posthog/more/apps.py": "from django.apps import AppConfig\nclass More(AppConfig):\n    name='posthog.more'\n"
            }
        )
        h.step(
            {
                "products/catalog/backend/migrations/0002_next.py": "from django.db import migrations\nclass Migration(migrations.Migration):\n    dependencies=[('catalog','0001_initial')]\n"
            }
        )


def test_last_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with stub_site():
        h = History(tmp_path, monkeypatch)
        config = (h.repo / "hoglint.toml").read_text().replace("\n[django]", "\n[django]\nscan_roots=['posthog.last']")
        path = "posthog/last.py"
        write(h.repo, "hoglint.toml", config)
        git(h.repo, "add", "-A")
        git(h.repo, "commit", "-qm", "config")
        h.step({path: "from django.db import models\nclass Last(models.Model): pass\n"})
        h.step({path: ""})
        assert any(row[0] == "django.models@1" and "NoModels" in str(row[-1]) for row in h.frames)


def test_consumers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with stub_site():
        h = History(tmp_path, monkeypatch)
        helper = "posthog/listener.py"
        receiver = "posthog/receiver.py"
        first = "posthog/aaa.py"
        second = "posthog/bbb.py"
        user = "from posthog.models.team.team import Team\nfrom posthog.listener import register\nfrom django.apps import apps\napps.get_model('posthog','Team')\nqs=Team.objects.all()\nqs.update()\ndef callback(*args):\n    import posthog.choice\nregister(callback)\n"
        sig = "from django.db.models.signals import post_save\n"
        entry = sig + "from django.dispatch import receiver\n@receiver(post_save)\ndef receive(**kw): pass\n"
        h.step({helper: sig, first: user, second: user, receiver: entry, "posthog/elsewhere.py": "v=1\n"})
        changed = h.step({"posthog/elsewhere.py": "v=2\n"})
        for name in ("relations", "get-model", "signals", "installs", "uses"):
            bound(changed, name, 1, 4)
        assert changed["django.uses@1"]["reused"] > 0
        h.step({helper: sig + "def register(callback): post_save.connect(callback)\n"})
        h.step({first: "from posthog import models\n"})
        h.step({second: user.replace("qs.update()", "qs.delete()")})
        shifted = h.step({receiver: "\n" + entry})
        for name in ("relations", "get-model", "signals", "installs", "uses"):
            bound(shifted, name, 1, 5)
        h.step({receiver: entry.replace("post_save", "pre_save"), helper: sig})
        path = "posthog/models/team/team.py"
        body = (h.repo / path).read_text()
        moved = h.step({path: "\n" + body})
        bound(moved, "relations", 10, 10)
        bound(moved, "uses", 1, 1)
        h.step({path: body.replace("models.Model", "object")})
        h.step({path: body})


def test_conflict_handle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:

    with stub_site():
        h = History(tmp_path, monkeypatch)
        original = NativeSink.refine_staged
        seen = []
        claimant = True

        def clash(sink: Any, producer: str, kinds: frozenset[str], staged: Any) -> None:
            graph = sink.graph
            ids, shapes, _, _ = graph.link.staged_columns(staged)
            handles = array("I", ids)
            first, last = handles[0], handles[-1]
            if claimant:
                graph.link.refine("first@1", array("I", [last]).tobytes(), ["planted"], [None], [[]])
            original(sink, producer, kinds, staged)
            seen.append(
                (
                    first,
                    last,
                    graph.failed_producers.get(producer),
                    graph.edges[first].shape,
                    graph.edges[last].shape,
                    shapes,
                )
            )

        monkeypatch.setattr(NativeSink, "refine_staged", clash)
        path = "posthog/aaa.py"
        h.step({path: "value=1\n"})
        before = seen[-1][1]
        h.step({path: "from posthog.models.team.team import Team\nTeam.objects.all()\n"})
        a, b = seen[-2:]
        assert a == b
        first, last, failure, head, tail, _ = b
        assert last != before
        assert first != last
        assert failure.kinds == frozenset({"reference"})
        assert failure.reason == f"sets shape of edge {last} (first@1 set 'planted') apart"
        assert head == ""
        assert tail == "planted"
        claimant = False
        h.step({path: "\nfrom posthog.models.team.team import Team\nTeam.objects.all()\n"})
        _, _, failure, head, tail, shapes = seen[-1]
        assert failure is None
        assert (head, tail) == (shapes[0], shapes[-1])


def test_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with stub_site():
        h = History(tmp_path, monkeypatch)
        settings = "posthog/settings/web.py"
        other = "ee/settings.py"
        web = (
            (h.repo / settings).read_text()
            + "\nPREFIX = ['posthog.middleware.TeamMiddleware']\nDYNAMIC='posthog.middleware.TeamMiddleware'\n"
        )
        extra = (h.repo / other).read_text() + "\nMIDDLEWARE = PREFIX\n"
        app = "products/catalog/backend/apps.py"
        ready = (h.repo / app).read_text() + "\n    def ready(self):\n        import posthog.middleware\n"
        caller = "posthog/alias.py"
        load = "from django.conf import settings\nfrom importlib import import_module as find\nfind(settings.DYNAMIC)\n"
        task = "posthog/tasks.py"
        admin = "posthog/admin.py"
        h.step(
            {caller: "v=1\n", settings: web, other: extra, app: ready, "posthog/auto.py": "app.autodiscover_tasks()\n"}
        )
        changed = h.step({caller: "v=2\n"})
        for name in ("loaders", "settings", "setting-loads", "app-setup", "autodiscovered"):
            bound(changed, name, 0, 0)
            assert changed["django." + name + "@1"].get("reused", 0) > 0
        h.step({caller: load})
        h.step({settings: "\n" + web, other: extra + "DYNAMIC='other'\n"})
        h.step({other: extra.replace("PREFIX", "OTHER"), caller: load.replace("find", "load")})
        h.step({task: "import posthog.middleware\n", admin: "import posthog.settings\n"})
        h.step(
            {app: ready.replace("posthog.middleware", "posthog.settings"), admin: "from posthog import middleware\n"}
        )
        h.step(
            {
                task: "import posthog.settings\n",
                settings: web.replace("posthog.middleware.TeamMiddleware", "posthog.new.TeamMiddleware"),
            }
        )
        h.step({"posthog/new.py": "class TeamMiddleware: pass\n"})
        h.step(
            {
                "products/reports/backend/apps.py": (h.repo / "products/reports/backend/apps.py").read_text()
                + "\n    def ready(self):\n        import posthog.middleware\n"
            }
        )


def test_drive_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with stub_site():
        h = History(tmp_path, monkeypatch)
        helper = "posthog/dispatch.py"
        first = "posthog/test/test_one.py"
        second = "posthog/test/test_two.py"
        test = "from posthog.dispatch import f0\ndef test_widget():\n    f0({'kind':'WidgetQuery'})\n"

        def chain(n: int) -> str:
            return (
                "from posthog.hogql_queries.query_runner import process_query_dict\n"
                + "".join(f"def f{i}(d): return f{i + 1}(d)\n" for i in range(n - 1))
                + f"def f{n - 1}(d): return process_query_dict(None,d)\n"
            )

        h.step({first: test, second: test, "posthog/elsewhere.py": "v=1\n"})
        steps = h.step({"posthog/elsewhere.py": "v=2\n"})
        row = steps["posthog.drives@1"]
        assert row["items"] == 0
        assert row["facts"] == 0
        unrelated = h.step({"posthog/another.py": "v=1\n"})
        assert unrelated["posthog.drives@1"]["items"] == 0
        h.step({helper: chain(16)})
        h.step({first: ""})
        h.step({helper: chain(17)})
        h.step({helper: chain(16).replace("process_query_dict(None,d)", "None")})


def test_columns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with stub_site():
        h = History(tmp_path, monkeypatch)
        path = "posthog/unrelated.py"
        h.step(
            {
                path: "v=1\n",
                **{
                    f"posthog/alias_{i}.py": "from django.apps import apps\napps.get_model('catalog','CatalogEntry')\n"
                    for i in range(70)
                },
            }
        )
        h.step({path: "v=2\n"})
        assert h.work["consumer_facts"] <= 50, h.work.get("fallback")
        assert h.work["pack_items_run"] <= 100
        assert h.work["column_files"] == 0
        h.step({"posthog/extra.py": "v=2\n"})
        assert h.work["column_files"] == 0
        assert h.work["consumer_facts"] <= 50
        assert h.work["consumer_facts"] - h.work["discovery_batch"] <= 50


def test_subscription_cost(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with stub_site():
        h = History(tmp_path, monkeypatch)
        path = "posthog/unrelated.py"
        h.step({path: "v=1\n", **{f"posthog/test/test_idle{i}.py": "x=1\n" for i in range(160)}})
        steps = h.step({path: "v=2\n"})
        scans = {name: v.get("whole_discovery", 0) for name, v in steps.items()}
        visits = {name: v.get("memo_entries", 0) for name, v in steps.items()}
        assert not any(scans.values()), scans
        assert all(v.get("discovery_owners", 0) <= 2 for v in steps.values())
        assert max(visits.values()) <= 4, visits
        assert max(v.get("memo_queries", 0) for v in steps.values()) <= 12, steps
        for step in ("django.signals", "django.installs", "posthog.drives"):
            assert steps[step + "@1"]["claim_visits"] <= 32


def test_discovery_rebind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with stub_site():
        h = History(tmp_path, monkeypatch)
        parent = "from django.db.models import Model as Parent\n"
        h.step(
            {
                "posthog/left.py": parent,
                "posthog/right.py": parent,
                "posthog/bases.py": "from posthog.left import Parent\n",
                "posthog/sub.py": "from posthog.bases import Parent\nclass SubscriptionChild(Parent): pass\n",
            }
        )
        key = "django.models@1"
        first = h.step({"posthog/bases.py": "from posthog.right import Parent\n"})
        assert not first[key].get("whole_discovery")
        assert first[key]["discovery_owners"] >= 2
        second = h.step({"posthog/right.py": "class Parent: pass\n"})
        assert second[key]["discovery_owners"] >= 2
        assert second[key]["memo_entries"] >= 1
        h.step({"posthog/right.py": parent})


def test_damage_in_subscriptions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with stub_site():
        h = History(tmp_path, monkeypatch)
        path = "posthog/subscription.py"
        h.step({path: "x=1\n"})
        db = next((tmp_path / "warm").rglob("memo/*.sqlite"))
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("UPDATE parts SET body=zeroblob(length(body))")
        changed = h.step({path: "x=2\n"})
        assert changed["django.signals@1"]["items"] > 100
        repaired = h.step({path: "x=3\n"})
        bound(repaired, "signals", 1, 2)


def test_an_item_the_memo_cannot_store_runs_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Such an item runs again on every build, and only it: the step's other items keep their answers."""
    with stub_site():
        h = History(tmp_path, monkeypatch)
        path = "posthog/subscription.py"
        h.step({path: "x=1\n"})
        keep = StepMemo.keep
        refused: list[str] = []

        def refuse(memo: StepMemo, key: str, *args: Any) -> Any:
            result = keep(memo, key, *args)
            if key == path:
                memo.fresh[part_of(key)].pop(key)
                refused.append(key)
            return result

        monkeypatch.setattr(StepMemo, "keep", refuse)
        for text in ("x=2\n", "x=3\n"):
            bound(h.step({path: text}), "signals", 1, 2)
        assert refused


def test_listing_delta(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with stub_site():
        h = History(tmp_path, monkeypatch)
        parent = "posthog/absent.py"
        leaf = "posthog/aaa_new.py"
        h.step({"posthog/consumer_model.py": "from posthog.absent import Base\nclass SubscriptionChild(Base): pass\n"})

        def narrow(steps: dict[str, Any]) -> None:
            for name in ("django.models@1", "django.uses@1"):
                assert not steps[name].get("whole_discovery"), steps[name]
                assert steps[name].get("discovery_owners", 0) < 10
            assert h.work["consumer_facts"] < 50

        narrow(h.step({leaf: "x=1\n"}))
        (h.repo / leaf).unlink()
        narrow(h.step({}))
        # A failed lookup has no existing file to subscribe to.
        steps = h.step({parent: "from django.db.models import Model as Base\n"})
        assert 2 <= steps["django.models@1"]["discovery_owners"] < 10
        (h.repo / parent).unlink()
        h.step({})


def test_import_subscription(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with stub_site():
        h = History(tmp_path, monkeypatch)
        path = "posthog/quiet.py"
        h.step({path: "x=1\n"})
        steps = h.step({path: "x=2\n"})
        assert steps["posthog.drives@1"].get("import_checks", 0) == 0
        assert steps["posthog.drives@1"].get("memo_queries", 0) <= 1
        assert h.work["import_probes"] <= 4
        from hoglint.native.build import NativeBuild  # noqa: PLC0415

        dependencies = NativeBuild.dependencies
        repeated = []

        def observe(build: NativeBuild, queries: list[tuple[str, str]]) -> list[list[str]]:
            before = build.link.import_probes()
            result = dependencies(build, queries)
            if any(kind == "importing" for kind, _ in queries):
                repeated.append(build.link.import_probes() - before)
            return result

        monkeypatch.setattr(NativeBuild, "dependencies", observe)
        alias = "from celery import autodiscover_tasks as alias\n"
        for text in (alias, "\n" + alias, ""):
            changed = h.step({path: text})
            assert sum(step.get("import_checks", 0) for step in changed.values()) == 1
        assert repeated == [0, 0, 0]


def test_batch_pack_inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A wide edit reads discovery and dependency postings in batches, with no second scope walk."""
    from hoglint.core.postings import Scopes  # noqa: PLC0415
    from hoglint.core.subscriptions import Pages  # noqa: PLC0415
    from hoglint.native.build import NativeBuild  # noqa: PLC0415

    with stub_site():
        history = History(tmp_path, monkeypatch)
        paths = {f"posthog/wide_{i}.py": "from celery import autodiscover_tasks\n" for i in range(40)}
        history.step(paths)
        read = Pages.read
        trace = NativeBuild.trace_with
        lazy: dict[str, int] = {}
        walks: list[int] = []

        def observe(self: Pages, name: str) -> dict[str, Any]:
            if name in self.old and name not in self.cache:
                kind = name.partition("/")[0]
                lazy[kind] = lazy.get(kind, 0) + 1
            return read(self, name)

        def watch(self: NativeBuild, tracer: Any) -> None:
            def visit(files: Scopes) -> Any:
                walks.append(len(files))
                return list.__iter__(files)

            with monkeypatch.context() as patch:
                patch.setattr(Scopes, "__iter__", visit)
                trace(self, tracer)

        monkeypatch.setattr(Pages, "read", observe)
        monkeypatch.setattr(NativeBuild, "trace_with", watch)
        changes = {name: "\n" + text for name, text in paths.items()}
        history.step(changes)
        assert not walks
        assert lazy["meta"] > 0
        assert not lazy.keys() & {"read", "depends", "reverse", "sources", "owner"}, lazy
