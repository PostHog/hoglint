"""`hoglint watched` on the model repository, with the preset in the derived form (`derive.py`):
the Isolated level claimed in `product.yaml`, coverage rules with no inputs, the structural zones.
The `depot` product holds one case per part of the watched set, each next to a clean neighbor (CASES.md,
`WA` cases); `racks` holds an unknown. Other copies hold a claim that cannot be read, a failed producer,
and the preset as it is, whose turbo claims `watched` reads too."""

from __future__ import annotations

import io
import json
import contextlib
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from hoglint.cli import Commands, Run
from hoglint.config import load_config
from hoglint.core.config import CoreConfig, PathGlobs
from hoglint.core.discovery import Discovery
from hoglint.globs import Braces, compile_glob
from hoglint.ledger.envelope import ConfigInputs
from hoglint.ledger.listing import WorktreeStatus
from hoglint.packs.django.app_setup import AppSetupImports
from native.require import native_module

from model_repo.derive import derive_preset
from model_repo.harness import PRESET, PRESET_IN_TREE, TREE, copy_tree, stub_site

DEPOT = "products/depot"


def lay_derived(repo: Path) -> None:
    (repo / PRESET_IN_TREE).write_text(derive_preset(PRESET.read_text()))
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)


def watched(repo: Path, work: Path) -> tuple[dict[str, Any], Commands]:
    """The answer of `hoglint watched` on `repo`, run in this process as the CLI runs it."""
    native_module()
    WorktreeStatus.taken.pop(repo.resolve(), None)
    work.mkdir(parents=True, exist_ok=True)
    commands = Commands(repo, work)
    out = io.StringIO()
    try:
        with stub_site(), contextlib.redirect_stdout(out):
            assert commands.watched(None, None, None) == 0
    finally:
        commands.snapshots.close()
    return json.loads(out.getvalue()), commands


@pytest.fixture(scope="module")
def derived(tmp_path_factory: pytest.TempPathFactory) -> tuple[dict[str, Any], Path]:
    work = tmp_path_factory.mktemp("watched")
    repo = work / "repo"
    copy_tree(repo)
    lay_derived(repo)
    answer, _ = watched(repo, work / "run")
    return answer, repo


def depot_files(answer: dict[str, Any]) -> dict[str, str]:
    return {path.removeprefix(f"{DEPOT}/"): why for path, why in answer["groups"]["depot"]["watched"].items()}


def test_a_product_yaml_key_claims_the_level(derived: tuple[dict[str, Any], Path]) -> None:
    answer, _ = derived
    groups = answer["groups"]
    assert answer["complete"], answer["problems"]
    assert groups["depot"]["claimed"] == f"{DEPOT}/product.yaml"
    assert groups["depot"]["passes"], groups["depot"]["reasons"]
    assert groups["shelf"]["claimed"] == "products/shelf/product.yaml"
    # `isolated: false` claims nothing; the turbo.json that narrows inputs no longer claims.
    assert groups["racks"]["claimed"] is None
    assert groups["inventory"]["claimed"] is None


@pytest.mark.parametrize(
    ("path", "why"),
    [
        # WA01: the items of a list a registration point registers, through a list that is an item.
        ("backend/temporal/__init__.py", "core runs this location by name"),
        ("backend/temporal/restock.py", "this file defines the item"),
        ("backend/temporal/activities.py", "this file defines the item"),
        ("backend/temporal/audit/__init__.py", "this file defines the item"),
        ("backend/temporal/audit/workflow.py", "this file defines the item"),
        # WA02: what a hook callback runs, in the four forms a callable takes.
        ("backend/logic/restock_rules.py", "ready() defines"),
        ("backend/logic/audit_trail.py", "a hook callback"),
        ("backend/logic/transfer.py", "a hook callback"),
        ("backend/logic/wording.py", "a hook callback"),
        ("backend/logic/alias_target.py", "a hook callback"),  # the hook imported under another name
        # WA03: the zones, non-Python files too.
        ("backend/facade/README.md", "structural: zone facade"),
        ("backend/presentation/views.py", "structural: zone presentation"),
        ("backend/migrations/max_migration.txt", "structural: zone migrations"),
        # WA04: the packages above a watched file.
        ("__init__.py", "structural: the package above a watched file"),
        ("backend/logic/__init__.py", "structural: the package above a watched file"),
    ],
)
def test_each_part_watches_its_file(derived: tuple[dict[str, Any], Path], path: str, why: str) -> None:
    files = depot_files(derived[0])
    assert path in files
    assert why in files[path]


@pytest.mark.parametrize(
    "path",
    [
        "backend/temporal/restock_helpers.py",  # WA01: behind an item, not an item
        "backend/temporal/schedule.py",  # WA01: in the location, registered by no list
        "backend/logic/cold.py",  # WA02: imported where no hook gets the callable
        "backend/logic/README.md",  # WA03: in no watched zone
        "backend/tools/__init__.py",  # WA04: above no watched file
        "backend/tools/cold_tool.py",
    ],
)
def test_a_clean_neighbor_stays_out(derived: tuple[dict[str, Any], Path], path: str) -> None:
    assert path not in depot_files(derived[0])


def test_the_closure_adds_what_the_watched_files_run(derived: tuple[dict[str, Any], Path]) -> None:
    answer, _ = derived
    closure = {path.removeprefix(f"{DEPOT}/") for path in answer["groups"]["depot"]["closure"]}
    assert set(depot_files(answer)) <= closure
    assert "backend/temporal/restock_helpers.py" in closure  # restock.py, an item, imports it
    assert "backend/logic/cold.py" in closure  # apps.py imports it
    assert "backend/tools/cold_tool.py" not in closure
    assert "backend/logic/README.md" not in closure


def test_the_group_graph_holds_the_groups_files_import(derived: tuple[dict[str, Any], Path]) -> None:
    graph = derived[0]["graph"]
    assert graph["depot"] == ["inventory"]
    assert graph["reports"] == ["batch_exports", "catalog", "inventory", "shelf"]
    assert "kiosk" not in graph  # no file of it imports or is imported


def test_the_closure_holds_the_paths_a_symlink_runs_through(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    copy_tree(repo)
    facade = repo / DEPOT / "backend/facade"
    (facade / "AGENTS.md").write_text("agents\n")
    (facade / "CLAUDE.md").symlink_to("hop.md")
    (facade / "hop.md").symlink_to("AGENTS.md")
    (facade / "dangling.md").symlink_to("gone.md")
    (repo / DEPOT / "backend/linked_logic").symlink_to("logic")
    (facade / "via_dir.md").symlink_to("../linked_logic/README.md")
    lay_derived(repo)
    answer, _ = watched(repo, tmp_path / "run")
    closure = {path.removeprefix(f"{DEPOT}/") for path in answer["groups"]["depot"]["closure"]}
    assert {"backend/facade/CLAUDE.md", "backend/facade/hop.md", "backend/facade/AGENTS.md"} <= closure
    assert "backend/facade/gone.md" in closure  # a dangling chain names its deleted file
    assert {"backend/linked_logic/README.md", "backend/logic/README.md"} <= closure


ZONE_ROOT_TREE = {
    # A product whose group label also takes a package outside its directory (ee/billing/), which
    # core and depot import.
    "products/billing/__init__.py": "",
    "products/billing/backend/__init__.py": "",
    "products/billing/backend/invoices.py": "def total(team_id):\n    return team_id\n",
    "products/depot/backend/quota_check.py": (
        "from ee.billing.quota import over_quota\n\n\ndef blocked(topic):\n    return over_quota(topic)\n"
    ),
    # A product with a module outside its directory that core reaches, so its group watches a
    # file under no zone root; that file imports a core file with the same label.
    "products/ai_observability/__init__.py": "",
    "products/ai_observability/backend/__init__.py": "",
    "products/ai_observability/backend/traces.py": "def trace(trace_id):\n    return trace_id\n",
    "posthog/temporal/ai_observability/prompts.py": 'PROMPT = "summarize {trace_id}"\n',
    "posthog/temporal/ai_observability/summarize.py": (
        "from posthog.temporal.ai_observability.prompts import PROMPT\n\n\n"
        "def summarize(trace_id: str) -> str:\n    return PROMPT.format(trace_id=trace_id)\n"
    ),
    "posthog/temporal/common/summaries.py": (
        "from posthog.temporal.ai_observability.summarize import summarize\n\n\n"
        "def nightly(trace_id):\n    return summarize(trace_id)\n"
    ),
    # A product directory the level does not select, which imports another product.
    "products/archive/__init__.py": "",
    "products/archive/backend/__init__.py": "",
    "products/archive/backend/shelving.py": (
        "from products.shelf.backend.facade.api import shelf_label\n\n\n"
        "def archived_label(shelf_id):\n    return shelf_label(shelf_id)\n"
    ),
}
ARCHIVE_OUTSIDE_THE_LEVEL = """
[[assign]]
match    = "products/archive/**"
set      = { tier = "core" }
override = true
"""


def test_a_file_belongs_to_the_group_of_the_zone_root_it_sits_under(tmp_path: Path) -> None:
    """WA24: the closure and the group graph read a file's group by where it sits (D128), as
    turbo-discover.js reads products/<x>/. ee/billing/ carries the billing label but sits under
    no root, so neither core's import of it nor depot's puts it in billing's closure or makes an
    edge; a watched file under no root brings no file it imports. A product directory the level
    does not select is still a node."""
    repo = tmp_path / "repo"
    copy_tree(repo)
    for path, text in ZONE_ROOT_TREE.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    config = repo / "hoglint.toml"
    config.write_text(config.read_text() + ARCHIVE_OUTSIDE_THE_LEVEL)
    lay_derived(repo)
    answer, _ = watched(repo, tmp_path / "run")
    assert answer["complete"], answer["problems"]
    groups, graph = answer["groups"], answer["graph"]
    assert not [path for path in groups["billing"]["closure"] if not path.startswith("products/billing/")]
    assert "billing" not in graph["depot"]
    products = {path.name for path in (repo / "products").iterdir() if path.is_dir()}
    assert set(graph) <= products
    summarize = "posthog/temporal/ai_observability/summarize.py"
    assert summarize in groups["ai_observability"]["watched"]
    assert summarize in groups["ai_observability"]["closure"]
    assert "posthog/temporal/ai_observability/prompts.py" not in groups["ai_observability"]["closure"]
    assert "archive" not in groups
    assert graph["archive"] == ["shelf"]


LIST_MODULE_TREE = {
    # A list a module of the location builds from other modules' items, which the facade hands
    # out under another name.
    "backend/temporal/metadata_settings.py": (
        "from products.depot.backend.temporal.enrich import EnrichWorkflow, enrich_activity\n"
        "from products.depot.backend.temporal.stats import compute_stats\n\n"
        "WORKFLOWS = [EnrichWorkflow]\n"
        "ACTIVITIES = [enrich_activity, compute_stats]\n"
    ),
    "backend/temporal/enrich.py": (
        "class EnrichWorkflow:\n    def run(self, table):\n        return table\n\n\n"
        "def enrich_activity(table):\n    return table\n"
    ),
    "backend/temporal/stats.py": "def compute_stats(table):\n    return table\n",
    "backend/temporal/sweep.py": "class SweepWorkflow:\n    def run(self, bin_id):\n        return bin_id\n",
    # A list the facade builds itself.
    "backend/facade/temporal.py": (
        "from products.depot.backend.temporal import ACTIVITIES, WORKFLOWS\n"
        "from products.depot.backend.temporal.metadata_settings import (\n"
        "    ACTIVITIES as METADATA_ACTIVITIES,\n"
        "    WORKFLOWS as METADATA_WORKFLOWS,\n"
        ")\n"
        "from products.depot.backend.temporal.sweep import SweepWorkflow\n\n"
        "SWEEP_WORKFLOWS = [SweepWorkflow]\n\n"
        '__all__ = ["ACTIVITIES", "METADATA_ACTIVITIES", "METADATA_WORKFLOWS", "SWEEP_WORKFLOWS", "WORKFLOWS"]\n'
    ),
}
LIST_MODULE_CORE = (
    "\nfrom products.depot.backend.facade.temporal import (\n"
    "    METADATA_ACTIVITIES as DEPOT_METADATA_ACTIVITIES,\n"
    "    METADATA_WORKFLOWS as DEPOT_METADATA_WORKFLOWS,\n"
    "    SWEEP_WORKFLOWS as DEPOT_SWEEP_WORKFLOWS,\n"
    ")\n\n"
    "METADATA_QUEUES = [\n"
    '    ("depot-metadata", DEPOT_METADATA_WORKFLOWS + DEPOT_SWEEP_WORKFLOWS, DEPOT_METADATA_ACTIVITIES),\n'
    "]\n"
)


def test_the_module_that_builds_a_registered_list_is_watched(
    derived: tuple[dict[str, Any], Path], tmp_path: Path
) -> None:
    """Core registers lists that a module builds from other modules' items: the list's module is
    watched next to the items' modules. A list the facade builds adds only its items' modules, as
    the facade is watched already."""
    repo = tmp_path / "repo"
    copy_tree(repo)
    for path, text in LIST_MODULE_TREE.items():
        (repo / DEPOT / path).write_text(text)
    command = repo / "posthog/management/commands/start_temporal_worker.py"
    command.write_text(command.read_text() + LIST_MODULE_CORE)
    lay_derived(repo)
    answer, _ = watched(repo, tmp_path / "run")
    assert answer["complete"], answer["problems"]
    assert answer["groups"]["depot"]["passes"], answer["groups"]["depot"]["reasons"]
    files = depot_files(answer)
    added = set(files) - set(depot_files(derived[0]))
    names = ["metadata_settings.py", "enrich.py", "stats.py", "sweep.py"]
    assert added == {f"backend/temporal/{name}" for name in names}
    assert all("core registers an item of a list" in files[path] for path in added)
    assert "backend/facade/temporal.py" in files


DECLARATION_TREE = {
    "posthog/temporal/common/registration.py": (
        "class QueueBinding:\n"
        "    def __init__(self, queue_setting, workflows=(), activities=()):\n"
        "        self.queue_setting = queue_setting\n\n\n"
        "class TemporalRegistration:\n"
        "    def __init__(self, queues=(), schedules=(), log_sources=()):\n"
        "        self.queues = queues\n"
    ),
    "products/shelf/backend/facade/temporal.py": (
        "from posthog.temporal.common.registration import QueueBinding, TemporalRegistration\n\n"
        "from products.shelf.backend.temporal import ACTIVITIES, WORKFLOWS\n"
        "from products.shelf.backend.temporal.logs import resolve_log_source\n"
        "from products.shelf.backend.temporal.schedule import reconcile_restock_schedule\n\n"
        "TEMPORAL = TemporalRegistration(\n"
        '    queues=(QueueBinding(queue_setting="SHELF_TASK_QUEUE", workflows=WORKFLOWS, activities=ACTIVITIES),),\n'
        "    schedules=(reconcile_restock_schedule,),\n"
        "    log_sources=(resolve_log_source,),\n"
        ")\n"
    ),
    "products/shelf/backend/temporal/__init__.py": (
        "from products.shelf.backend.temporal.restock import RestockShelfWorkflow, restock_activity\n\n"
        "WORKFLOWS = (RestockShelfWorkflow,)\n"
        "ACTIVITIES = (restock_activity,)\n"
    ),
    "products/shelf/backend/temporal/restock.py": (
        "from products.shelf.backend.temporal.restock_helpers import batch\n\n\n"
        "class RestockShelfWorkflow:\n    def run(self, shelf_id):\n        return batch(shelf_id)\n\n\n"
        "def restock_activity(shelf_id):\n    return shelf_id\n"
    ),
    "products/shelf/backend/temporal/restock_helpers.py": "def batch(shelf_id):\n    return [shelf_id]\n",
    "products/shelf/backend/temporal/schedule.py": "async def reconcile_restock_schedule(client):\n    return client\n",
    "products/shelf/backend/temporal/logs.py": "def resolve_log_source(workflow_type, workflow_id):\n    return None\n",
    # A declaration bound by an import is built where no loader reads it as one.
    "products/racks/backend/temporal/registration.py": (
        "from posthog.temporal.common.registration import TemporalRegistration\n\nTEMPORAL = TemporalRegistration()\n"
    ),
    "products/racks/backend/facade/temporal.py": (
        "from products.racks.backend.temporal import WORKFLOWS\n"
        "from products.racks.backend.temporal.registration import TEMPORAL\n\n"
        '__all__ = ["TEMPORAL", "WORKFLOWS"]\n'
    ),
}


def test_a_declaration_a_registry_loads_is_read_like_a_registered_list(tmp_path: Path) -> None:
    """A registry's loader reads `TEMPORAL` in each facade: the modules that define the workflows,
    activities and callbacks the declaration names are watched, with the module that builds the
    list they come from; core's record classes and a helper behind an item are not. A declaration
    bound by an import is unread."""
    repo = tmp_path / "repo"
    copy_tree(repo)
    for path, text in DECLARATION_TREE.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    lay_derived(repo)
    answer, _ = watched(repo, tmp_path / "run")
    assert answer["complete"], answer["problems"]
    shelf = answer["groups"]["shelf"]
    assert shelf["passes"], shelf["reasons"]
    registered = {path for path, why in shelf["watched"].items() if "core loads a declaration" in why}
    temporal = "products/shelf/backend/temporal"
    assert registered == {
        f"{temporal}/restock.py",
        f"{temporal}/schedule.py",
        f"{temporal}/logs.py",
    }
    # The facade and the list's module are watched by the registry's and the location's covers first.
    assert {"products/shelf/backend/facade/temporal.py", f"{temporal}/__init__.py"} <= set(shelf["watched"])
    assert f"{temporal}/restock_helpers.py" not in shelf["watched"]
    unread = "products.racks.backend.facade.temporal.TEMPORAL"
    assert any(unread in reason for reason in answer["groups"]["racks"]["reasons"])


def test_an_unread_list_item_is_the_lists_products_unknown(derived: tuple[dict[str, Any], Path]) -> None:
    racks = derived[0]["groups"]["racks"]
    assert not racks["passes"]
    assert any("cannot read every item" in reason for reason in racks["reasons"])


def test_a_hook_declares_which_arguments_hand_it_a_callable(derived: tuple[dict[str, Any], Path]) -> None:
    """WA07: a hook whose table declares no callable argument takes a local URL as data, so `depot`
    passes; a declared callable argument that is a parameter cannot be told, so `racks` cannot."""
    groups = derived[0]["groups"]
    assert groups["depot"]["passes"], groups["depot"]["reasons"]
    unknowns = [reason for reason in groups["racks"]["reasons"] if "cannot place" in reason]
    assert any("register_restock_hook" in reason for reason in unknowns), groups["racks"]["reasons"]


def test_a_connect_on_a_computed_signal_is_its_groups_unknown(
    derived: tuple[dict[str, Any], Path], tmp_path: Path
) -> None:
    """RD08: a receiver connected to `getattr(signals, "post_save")` cannot be placed, so `racks`
    holds an unknown; the same receiver on `post_save.connect` is watched as before. In a copy, the
    computed form in `depot` makes the group that passed fail, and the answer stays complete."""
    racks = derived[0]["groups"]["racks"]
    assert any("<expression>" in reason for reason in racks["reasons"]), racks["reasons"]
    assert "holds a receiver" in racks["watched"]["products/racks/backend/team_watch.py"]
    repo = tmp_path / "repo"
    copy_tree(repo)
    listeners = repo / "products/racks/backend/team_listeners.py"
    (repo / DEPOT / "backend/team_listeners.py").write_text(listeners.read_text())
    lay_derived(repo)
    answer, _ = watched(repo, tmp_path / "run")
    assert answer["complete"], answer["problems"]
    depot = answer["groups"]["depot"]
    assert not depot["passes"]
    assert any("<expression>" in reason for reason in depot["reasons"]), depot["reasons"]


STREAM_JOB = """from products.depot.backend.dispatch import route_change


class StreamJob:
    def __init__(self, reader, handlers):
        self.reader = reader
        self.handlers = handlers

    def run(self):
        self.reader.{call}
        return route_change(self.reader)
"""


@pytest.mark.parametrize(
    ("call", "passes"),
    [("connect()", True), ("connect(timeout=5)", True), ("connect(*self.handlers)", False)],
)
def test_a_connect_that_hands_no_receiver_is_no_unknown(call: str, passes: bool, tmp_path: Path) -> None:
    """A file that imports a module named `dispatch` may connect signals, but `Signal.connect`
    takes a receiver: a `.connect` that hands none is a client's, and `depot` still passes. One
    that may hand a receiver through `*` stays the group's unknown."""
    repo = tmp_path / "repo"
    copy_tree(repo)
    (repo / DEPOT / "backend/dispatch.py").write_text("def route_change(reader):\n    return reader\n")
    (repo / DEPOT / "backend/stream_job.py").write_text(STREAM_JOB.format(call=call))
    lay_derived(repo)
    answer, _ = watched(repo, tmp_path / "run")
    assert answer["complete"], answer["problems"]
    depot = answer["groups"]["depot"]
    assert depot["passes"] is passes, depot["reasons"]
    assert any("self.reader" in reason for reason in depot["reasons"]) is not passes, depot["reasons"]


def test_a_task_module_celery_autodiscovers_is_watched_with_its_imports(derived: tuple[dict[str, Any], Path]) -> None:
    """CE01: `app.autodiscover_tasks()` imports the `tasks` module of each installed app, which no
    import names, so the module and what it imports at module level are watched; an import inside
    its function is not."""
    catalog = derived[0]["groups"]["catalog"]["watched"]
    assert "Celery imports this module" in catalog["products/catalog/backend/digests/tasks.py"]
    assert "task module of the product" in catalog["products/catalog/backend/logic/digest_lines.py"]
    assert "products/catalog/backend/logic/digest_format.py" not in catalog


def replace_in(repo: Path, path: str, old: str, new: str) -> None:
    file = repo / path
    text = file.read_text()
    assert old in text, (path, old)
    file.write_text(text.replace(old, new))


def install_the_digests_app_by(config: str, base: str = "") -> Callable[[Path], None]:
    """The sub-app installed by its AppConfig class `DigestsConfig`, whose class body is `config`,
    and whose base, when `base` is given, is `DigestsBase` from `digests/base.py` with that body."""

    def change(repo: Path) -> None:
        digests = repo / "products/catalog/backend/digests"
        parent, imports = "AppConfig", "from django.apps import AppConfig\n"
        if base:
            (digests / "base.py").write_text(f"from django.apps import AppConfig\n\n\n{base}")
            parent, imports = "DigestsBase", "from products.catalog.backend.digests.base import DigestsBase\n"
        (digests / "apps.py").write_text(
            f"{imports}\n"
            'NAME = ".".join(["products", "catalog", "backend", "digests"])\n\n\n'
            f"class DigestsConfig({parent}):\n{config}"
        )
        replace_in(
            repo,
            "posthog/settings/web.py",
            '"products.catalog.backend.digests",',
            '"products.catalog.backend.digests.apps.DigestsConfig",',
        )

    return change


LITERAL_BASE = 'class DigestsBase(AppConfig):\n    name = "products.catalog.backend.shelfless"\n'
DIGESTS_CONFIG = "products.catalog.backend.digests.apps"


def call_autodiscovery_as(call: str) -> Callable[[Path], None]:
    return lambda repo: replace_in(repo, "posthog/celery.py", "app.autodiscover_tasks()", call)


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        pytest.param(
            call_autodiscovery_as("app.autodiscover_tasks(lambda: TASK_APPS)"), "celery.py:5", id="package-list"
        ),
        pytest.param(
            call_autodiscovery_as('app.autodiscover_tasks(related_name="jobs.periodic")'), "celery.py:5", id="dotted"
        ),
        pytest.param(call_autodiscovery_as("discover = app.autodiscover_tasks\ndiscover()"), "celery.py:5", id="alias"),
        pytest.param(call_autodiscovery_as('getattr(app, "autodiscover_tasks")()'), "celery.py:5", id="getattr"),
        pytest.param(
            call_autodiscovery_as("import functools\nfunctools.partial(app.autodiscover_tasks, force=True)()"),
            "celery.py:6",
            id="partial",
        ),
        pytest.param(
            call_autodiscovery_as('getattr(app, f"autodiscover_tasks")()'), "celery.py:5", id="getattr-fstring"
        ),
        pytest.param(
            call_autodiscovery_as(
                "from celery.loaders.base import autodiscover_tasks as discover\ndiscover([], related_name=None)"
            ),
            "celery.py:5",
            id="imported-function",
        ),
        pytest.param(install_the_digests_app_by("    name = NAME\n"), DIGESTS_CONFIG, id="app-name"),
        pytest.param(
            install_the_digests_app_by('    name = "products.catalog.backend.shelfless"\n    name = NAME\n'),
            DIGESTS_CONFIG,
            id="app-name-literal-then-computed",
        ),
        pytest.param(
            install_the_digests_app_by('    name = "products.catalog.backend"\n    name += ".digests"\n'),
            DIGESTS_CONFIG,
            id="app-name-augmented",
        ),
        pytest.param(
            install_the_digests_app_by("    if NAME:\n        name = NAME\n", LITERAL_BASE),
            DIGESTS_CONFIG,
            id="app-name-under-if-over-a-base",
        ),
        pytest.param(
            install_the_digests_app_by(
                "    try:\n        name = NAME\n    except ValueError:\n        pass\n", LITERAL_BASE
            ),
            DIGESTS_CONFIG,
            id="app-name-under-try-over-a-base",
        ),
        pytest.param(
            install_the_digests_app_by('    name, label = NAME, "digests"\n', LITERAL_BASE),
            DIGESTS_CONFIG,
            id="app-name-unpacked-over-a-base",
        ),
        pytest.param(
            install_the_digests_app_by(
                '    name = "products.catalog.backend.shelfless"\n\n\nDigestsConfig.name = NAME\n'
            ),
            DIGESTS_CONFIG,
            id="app-name-stored-after-the-class",
        ),
        pytest.param(
            install_the_digests_app_by("    name = NAME\n", "DigestsBase = object\n"),
            DIGESTS_CONFIG,
            id="class-entry-no-app-config",
        ),
    ],
)
def test_a_celery_autodiscovery_hoglint_cannot_read_leaves_the_answer_incomplete(
    change: Callable[[Path], None], problem: str, tmp_path: Path
) -> None:
    """CE03: in a copy, an autodiscovery whose task modules hoglint cannot name fails the Django
    pack's loads producer, so `digests/tasks.py` is never silently left out."""
    repo = tmp_path / "repo"
    copy_tree(repo)
    change(repo)
    lay_derived(repo)
    answer, _ = watched(repo, tmp_path / "run")
    assert not answer["complete"]
    loads = [p for p in answer["problems"] if "django.loaders@1" in p]
    assert loads, answer["problems"]
    assert problem in loads[0], answer["problems"]


def test_the_same_tree_gives_the_same_bytes(derived: tuple[dict[str, Any], Path], tmp_path: Path) -> None:
    answer, repo = derived
    again, _ = watched(repo, tmp_path / "again")
    assert json.dumps(again, sort_keys=True) == json.dumps(answer, sort_keys=True)


def covered(covers: list[str], path: str) -> bool:
    """Whether the `covers` patterns take a path, read as gitignore reads them: in order, the last
    pattern that matches deciding, `!` leaving a path out."""
    taken = False
    for pattern in covers:
        if PathGlobs((pattern.removeprefix("!"),)).matches(path):
            taken = not pattern.startswith("!")
    return taken


def assert_includes_come_first(covers: list[str]) -> None:
    """The contract of `covers`: never empty, and every include before every exclusion, so a
    reader that applies the patterns in order gets the analyzed files."""
    assert covers, "covers is empty"
    first_exclusion = next((at for at, pattern in enumerate(covers) if pattern.startswith("!")), len(covers))
    assert all(not pattern.startswith("!") for pattern in covers[:first_exclusion]), covers
    assert all(pattern.startswith("!") for pattern in covers[first_exclusion:]), covers
    assert first_exclusion > 0, covers


@pytest.mark.parametrize(
    "core",
    [CoreConfig(), CoreConfig(include_hidden=True), CoreConfig(excludes=("/build/", "docs/**", "vendored"))],
    ids=["default", "hidden-included", "excludes"],
)
def test_covers_lists_every_include_before_every_exclusion(core: CoreConfig) -> None:
    assert_includes_come_first(Discovery(core).covers())


class ListedSnapshot:
    """The source files of a list of paths, as discovery reads a snapshot."""

    def __init__(self, paths: list[str]) -> None:
        self.paths = paths

    @property
    def root(self) -> Path:
        return TREE

    def source_paths(self, patterns: tuple[str, ...]) -> list[str]:
        return sorted(path for path in self.paths if path.endswith((".py", ".pyi")))


# What discovery skips, next to the model repository's own files: a hidden directory, a hidden
# file and a file in a hidden directory deeper down. The excluded eval trees (RY03) and the
# non-Python files are the repository's own.
HIDDEN_SAMPLES = (".github/scripts/release.py", "posthog/.cache_stub.py", "products/depot/.generated/models.pyi")


def test_covers_takes_the_files_discovery_analyzes_and_no_other(derived: tuple[dict[str, Any], Path]) -> None:
    answer, _ = derived
    config = load_config(TREE, TREE / "hoglint.toml")
    discovery = Discovery(ConfigInputs.of(config).core)
    assert answer["covers"] == discovery.covers()
    assert_includes_come_first(answer["covers"])
    paths = [path.relative_to(TREE).as_posix() for path in TREE.rglob("*") if path.is_file()]
    paths += list(HIDDEN_SAMPLES)
    analyzed = set(discovery.run(ListedSnapshot(paths)).analyzed)
    skipped = ["products/racks/evals/bridge.py", "products/depot/product.yaml", "package.json", *HIDDEN_SAMPLES]
    assert set(skipped) <= set(paths) - analyzed, sorted(set(skipped) - set(paths))
    assert analyzed, "discovery analyzed nothing"
    wrong = sorted(path for path in paths if covered(answer["covers"], path) != (path in analyzed))
    assert wrong == []


# Paths of each kind discovery tells apart: plain source files, a hidden directory, a hidden file,
# a hidden directory deeper down, paths that each exclude form leaves out, and non-Python files,
# one of them under a directory named like a source file.
SAMPLE_PATHS = [
    "core/api.py",
    "products/depot/models.pyi",
    *HIDDEN_SAMPLES,
    "build/gen.py",
    "docs/conf.py",
    "vendored/lib.py",
    "pkg/vendored/inner.py",
    "README.md",
    "pkg/data.json",
    "generated.py/schema.json",
    "pkg/stubs.pyi/notes.txt",
]


@pytest.mark.parametrize(
    "core",
    [CoreConfig(), CoreConfig(include_hidden=True), CoreConfig(excludes=("/build/", "docs/**", "vendored"))],
    ids=["default", "hidden-included", "excludes"],
)
def test_covers_agrees_with_discovery_on_each_kind_of_path(core: CoreConfig) -> None:
    discovery = Discovery(core)
    analyzed = set(discovery.run(ListedSnapshot(SAMPLE_PATHS)).analyzed)
    assert ("core/api.py" in analyzed, ".github/scripts/release.py" in analyzed) == (True, core.include_hidden)
    wrong = sorted(path for path in SAMPLE_PATHS if covered(discovery.covers(), path) != (path in analyzed))
    assert wrong == []


@pytest.mark.parametrize("path", ["generated.py/inner.py", "pkg/stubs.pyi/inner.pyi"])
def test_covers_leaves_out_a_source_file_under_a_directory_named_like_one(path: str) -> None:
    """Discovery analyzes such a file, but `covers` lists it as not covered, on purpose: a pattern
    that matches the directory would cover every file under it, and a reader that takes a file as
    not covered only widens what it selects."""
    discovery = Discovery(CoreConfig())
    assert path in discovery.run(ListedSnapshot([path])).analyzed
    assert not covered(discovery.covers(), path)


def plain_reading(repo: Path, run: Run) -> set[str]:
    """Every product's watched files read the plain way: the paths the level's coverage rules
    need (a location by its `__init__.py`, else the modules directly inside it), every tracked file
    of a product under a watched zone's paths, and each package `__init__.py` above one of those in
    the same product."""
    config, modules = run.config, set(run.graph.modules.values())
    level = config.levels["isolated"]
    found: set[str] = set()
    for rule_id in level.requires:
        for path in run.result.runs[rule_id].required:
            if not path.endswith("/"):
                found.add(path)
            elif f"{path}__init__.py" in modules:
                found.add(f"{path}__init__.py")
            else:
                found.update(m for m in modules if m.startswith(path) and "/" not in m[len(path) :])
    tracked = subprocess.run(["git", "-C", str(repo), "ls-files"], capture_output=True, text=True, check=True)
    zones = config.zones.by_name()
    globs = [compile_glob(glob, Braces.ALTERNATION) for zone in level.watch_zones for glob in zones[zone].paths]
    for path in tracked.stdout.splitlines():
        parts = path.split("/")
        if parts[0] == "products" and len(parts) > 2 and any(g.match("/".join(parts[2:])) for g in globs):
            found.add(path)
    products = {path for path in found if path.startswith("products/") and path.count("/") > 1}
    for path in sorted(products):
        product = "/".join(path.split("/")[:2])
        directory = path.rsplit("/", 1)[0]
        while directory.startswith(product):
            if f"{directory}/__init__.py" in modules:
                products.add(f"{directory}/__init__.py")
            directory = directory.rsplit("/", 1)[0]
    return products


def test_watched_is_the_required_paths_the_zones_the_entries_and_the_packages_above(
    derived: tuple[dict[str, Any], Path], tmp_path: Path
) -> None:
    """The guard on the derivation: the sets equal a plain reading of their parts."""
    answer, repo = derived
    WorktreeStatus.taken.pop(repo.resolve(), None)
    (tmp_path / "parts").mkdir()
    commands = Commands(repo, tmp_path / "parts")
    try:
        with stub_site():
            run = commands.runner.run(repo)
    finally:
        commands.snapshots.close()
    found = {path for group in answer["groups"].values() for path in group["watched"]}
    assert found == plain_reading(repo, run)


def test_a_claim_that_does_not_read_makes_the_answer_incomplete(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    copy_tree(repo)
    (repo / DEPOT / "product.yaml").write_text("name: depot\nisolated: maybe\n")
    lay_derived(repo)
    answer, _ = watched(repo, tmp_path / "run")
    assert not answer["complete"]
    assert any("is not true or false" in problem for problem in answer["problems"])


def test_a_failed_producer_makes_the_answer_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(self: AppSetupImports) -> list:
        raise RuntimeError("planted")

    # A previous watched run can satisfy the setup fold without calling the planted producer.
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(AppSetupImports, "produce", fail)
    repo = tmp_path / "repo"
    copy_tree(repo)
    lay_derived(repo)
    answer, _ = watched(repo, tmp_path / "run")
    assert not answer["complete"]
    assert any("planted" in problem for problem in answer["problems"])


READER = "posthog/api/shelf_labels.py"
BROKEN = {
    "syntax_error": b"from products.shelf.backend.logic.labels import label_for\ndef broken(:\n    pass\n",
    "decode_error": b"from products.shelf.backend.logic.labels import label_for\nNAME = '\xe9'\n",
}


@pytest.mark.parametrize("status", sorted(BROKEN))
def test_a_file_hoglint_cannot_parse_makes_the_answer_incomplete(status: str, tmp_path: Path) -> None:
    """The reader of `LE03` reaches `shelf`'s labels module past the export. When the reader does not
    parse or decode, its import is unknown, so the watched sets may be too small: the answer is
    incomplete, never `shelf` passing with `labels.py` left out."""
    repo = tmp_path / "repo"
    copy_tree(repo)
    (repo / READER).write_bytes(BROKEN[status])
    lay_derived(repo)
    answer, _ = watched(repo, tmp_path / "run")
    assert not answer["complete"]
    unread = [p for p in answer["problems"] if p.startswith(f"source:unreadable: {READER} could not be parsed")]
    assert len(unread) == 1, answer["problems"]
    assert f"({status}, line 2" in unread[0]


@pytest.mark.parametrize(
    "head",
    [
        b"lazy from products.shelf.backend.logic.labels import label_for\n",
        b"# -*- coding: latin-1 -*-\nNAME = '\xe9'\nfrom products.shelf.backend.logic.labels import label_for\n",
    ],
    ids=["lazy-import", "latin-1-cookie"],
)
def test_a_reader_python_accepts_keeps_its_file_watched(head: bytes, tmp_path: Path) -> None:
    """The reader of `LE03` as a PEP 810 lazy import, and in a latin-1 file: both are valid Python,
    so the answer is complete and `shelf`'s labels module stays watched."""
    repo = tmp_path / "repo"
    copy_tree(repo)
    rest = (repo / READER).read_bytes().split(b"\n", 1)[1]
    (repo / READER).write_bytes(head + rest)
    lay_derived(repo)
    answer, _ = watched(repo, tmp_path / "run")
    assert answer["complete"], answer["problems"]
    assert "products/shelf/backend/logic/labels.py" in answer["groups"]["shelf"]["watched"]


def test_turbo_claims_and_inputs_read_the_same_way(tmp_path: Path) -> None:
    """The preset as it is: the narrowed turbo.json claims, and the coverage rules with inputs
    record the same paths."""
    repo = tmp_path / "repo"
    copy_tree(repo)
    answer, _ = watched(repo, tmp_path / "run")
    assert answer["groups"]["shelf"]["claimed"] == "products/shelf/turbo.json"
    assert "products/shelf/backend/logic/count.py" in answer["groups"]["shelf"]["watched"]


def test_a_failed_key_claim_has_no_input_list_to_add_to(tmp_path: Path) -> None:
    """The claim texts follow the adapter: a claim read from a key names no list to add a file to."""
    repo = tmp_path / "repo"
    copy_tree(repo)
    (repo / "products/racks/product.yaml").write_text("name: racks\nisolated: true\n")
    lay_derived(repo)
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "-C", str(repo), *identity, "commit", "-q", "-m", "tree"], check=True)
    WorktreeStatus.taken.pop(repo.resolve(), None)
    (tmp_path / "run").mkdir()
    commands = Commands(repo, tmp_path / "run")
    out = io.StringIO()
    try:
        with stub_site(), contextlib.redirect_stdout(out):
            assert commands.check(False, False, False) == 1
    finally:
        commands.snapshots.close()
    text = out.getvalue()
    assert "racks claims isolated in products/racks/product.yaml" in text
    assert "To remove the claim in products/racks/product.yaml, stop and tell the person." in text
    assert "add the file to the watched inputs" not in text
