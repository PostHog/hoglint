"""The staged checks of `bin/prove`: the commit hook's check with the answer stores on against the
same check with them off. A hand-off that links from a stored root must equal a cold run (partial
equals cold), one the bound sends cold must equal it too, and the quick check must give the full
check's verdict (the quick-check oracle)."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hoglint.native.parity import seed_env
from hoglint.native.replay import SEEDS, THREADS
from model_repo.harness import copy_tree
from model_repo.test_hook_lines import BAD_IMPORT, SHELF_FIX
from model_repo.test_hook_output import FAILING_CLAIMS, LOADER, SHELF_COUNTS, git, move_in_product, one_finding, write

from prove.base import Check, Context, Outcome, clone
from prove.hook_run import FAR_HAND_OFF, HAND_OFF, HOOK

STORES_ON = {"HOGLINT_NO_ANSWER_CACHE": ""}
STORES_OFF = {"HOGLINT_NO_ANSWER_CACHE": "1"}
# A module two others import a function from.
SHELF_COUNT = "products/shelf/backend/logic/count.py"
# The settings whose values a core file loads by name (`import_string(settings.SHELF_HEADER)`).
LOADER_SETTINGS = "posthog/settings/loaders.py"
# Added to the seeded tree: a dataclass and its subclass in another module, a builder that hands a
# record class to a `Config` whose module the edit swaps, and a foundation product's model that
# relates to the feature product's model a setting names, a finding the seed ledger records.
PARENT_RECORD = "posthog/base_record.py"
BUILDER = "posthog/builder.py"
USER_SETTINGS = "posthog/settings/users.py"
RECORDS = {
    PARENT_RECORD: "from dataclasses import dataclass\n\n\n@dataclass\nclass Parent:\n    key: int\n",
    "posthog/child_record.py": "from posthog.base_record import Parent\n\n\nclass Child(Parent):\n    pass\n",
    BUILDER: "from posthog.rec import Rec\n\n\ndef build():\n    from posthog.records import Config\n\n    return Config(model=Rec)\n",
    "posthog/rec.py": "from dataclasses import dataclass\n\n\n@dataclass\nclass Rec:\n    KIND = 'a'\n",
    "posthog/records.py": "class Config:\n    pass\n",
    "posthog/other_records.py": "class Config(metaclass=type):\n    pass\n",
    "posthog/watcher.py": "from posthog.rec import Rec\n\nITEMS = [Rec.KIND]\n",
    USER_SETTINGS: 'AUTH_USER_MODEL = "inventory.StockItem"\n',
    "products/access_control/backend/rule_owner.py": "from django.conf import settings\nfrom django.db import models\n\n\nclass RuleOwner(models.Model):\n    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)\n",
}


def without_focus(report: dict[str, Any]) -> dict[str, Any]:
    """A report without `lines.focus`, which names the mode the check took: with the stores off the
    hook prints none, and every other field is the same whichever mode decided."""
    lines = report.get("lines")
    if isinstance(lines, dict):
        lines = {key: value for key, value in lines.items() if key != "focus"}
        return {**report, "lines": lines}
    return report


def blocking(report: dict[str, Any]) -> tuple[list[tuple[str, str]], list[tuple[str, str, str, int]]]:
    """The problems and the findings of a report that block the commit."""
    problems = sorted((p["kind"], p.get("title", "")) for p in report.get("problems", []) if p["blocking"])
    findings = sorted(
        (f["rule"], " ".join(f["identity"]), str(f["path"]), f["line"] or 0)
        for f in report.get("findings", [])
        if f["blocking"]
    )
    return problems, findings


@dataclass(frozen=True)
class HookSample:
    """What one hook check printed, what its stored-root readers did, and how many pack items it
    ran."""

    code: int
    stdout: bytes
    report: dict[str, Any]
    readers: list[dict[str, Any]]
    items: int

    def mode(self) -> str:
        focus = (self.report.get("lines") or {}).get("focus") or {}
        return f"{focus.get('mode', 'none')}: {focus.get('reason', '')}"

    def verdict(self) -> tuple[int, bytes, str]:
        """Exit, stdout and the JSON report without the mode, as one comparable value."""
        return self.code, self.stdout, json.dumps(without_focus(self.report), sort_keys=True)

    def blocking(self) -> tuple[int, Any]:
        return self.code, blocking(self.report)

    def root_link(self) -> str:
        """What is wrong with this run's link from a stored root under the oracle, or ""."""
        if len(self.readers) != 1:
            return f"{len(self.readers)} root readers, expected 1"
        work = self.readers[0]
        if work["full_path"] != "candidates":
            return f"linked {work['full_path']} ({work['fallback']}), not from the root"
        if work["graph_differences"] != []:
            return f"the oracle found graph differences: {work['graph_differences']}"
        if not work["reused"]:
            return "linked from the root and reused nothing"
        return ""

    def far_link(self, first_items: int) -> str:
        """What is wrong with this run's link when every stored root is out of reach, or "". It
        links cold, as a plain full check does, so its pack memo keeps no subscriptions, and it
        reuses pack outputs through the item frames the first run stored: it runs fewer pack items
        than the first run, which ran `first_items`."""
        if len(self.readers) != 1:
            return f"{len(self.readers)} root readers, expected 1"
        work = self.readers[0]
        if work["full_path"] != "cold" or not str(work["fallback"]).startswith("the stored root is"):
            return f"linked {work['full_path']} ({work['fallback']}), not cold past the bound"
        if work["memo_staged"] is not False:
            return f"its pack memo kept subscriptions ({work['memo_staged']}), as only a link from a root needs"
        if self.items >= first_items:
            return f"ran {self.items} pack items, the first run {first_items}: no item frame served it"
        return ""


class HookRunner:
    """Runs `check --index --lines` through `prove.hook_run` in `root` with `python`, one process
    per check, and logs each run to `log`."""

    def __init__(self, context: Context, python: Path, root: Path, site: str, log: Path, env: dict[str, str]) -> None:
        self.context = context
        self.python = python
        self.root = root
        self.site = site
        self.log = log
        self.env = env

    def run(self, repo: Path, label: str, mode: str, cache: Path, extra: dict[str, str]) -> HookSample:
        out = cache.parent / f"{label}.json"
        stats = cache.parent / f"{label}.stats.json"
        out.unlink(missing_ok=True)
        argv = [str(self.python), "-m", "prove.hook_run", str(stats), mode, self.site]
        argv += ["--repo", str(repo), "check", "--index", "--lines", "--json-out", str(out)]
        env = {**self.context.env("staged", self.env), **extra, "XDG_CACHE_HOME": str(cache)}
        done = subprocess.run(argv, env=env, cwd=self.root, capture_output=True, check=False)
        with self.log.open("ab") as handle:
            handle.write(f"\n{label} exit {done.returncode}\n".encode() + done.stdout + done.stderr)
            if stats.exists():
                handle.write(stats.read_bytes() + b"\n")
        # Exit 3 is a check that could not run, which is no verdict to compare.
        if done.returncode == 3 or not out.exists() or not stats.exists():
            raise RuntimeError(f"{label} exited {done.returncode} without a verdict, see {self.log}")
        recorded = json.loads(stats.read_bytes())
        report = json.loads(out.read_bytes())
        return HookSample(done.returncode, done.stdout, report, recorded["readers"], recorded["pack_items_run"])


def body(repo: Path) -> None:
    path = repo / SHELF_COUNTS
    line = "    return shelf_count(team_id)"
    path.write_text(path.read_text().replace(line, line + " + 1"))


def rename(repo: Path) -> None:
    move_in_product(repo)
    one_finding(repo)


def stale(repo: Path) -> None:
    write(repo, SHELF_COUNTS, SHELF_FIX)


def bad_import(repo: Path) -> None:
    path = repo / SHELF_COUNTS
    path.write_text(path.read_text() + BAD_IMPORT)


def loader(repo: Path) -> None:
    write(repo, "posthog/api/plugin_loader.py", LOADER)


def renamed_export(repo: Path) -> None:
    """A name two other modules import goes away: their bindings change, so a partial link must
    link them again although the commit does not stage them."""
    path = repo / SHELF_COUNT
    path.write_text(path.read_text().replace("def shelf_count(", "def shelf_total("))


def setting_value(repo: Path) -> None:
    """A setting that a file loads by name now names a product function. The load's edge sits in
    the caller's file, which the commit does not stage, so the quick check leaves it to a first
    run."""
    path = repo / LOADER_SETTINGS
    old = 'SHELF_HEADER = "posthog.api.listed_later.shelf_total"'
    path.write_text(
        path.read_text().replace(old, 'SHELF_HEADER = "products.legacy.backend.logic.labeler.widget_label"')
    )


def loaded_setting_off_its_target(repo: Path) -> None:
    """A loaded setting leaves its ledgered product function for core code: the ledger line of the
    load goes stale in a file the commit does not stage, so the full check blocks."""
    path = repo / LOADER_SETTINGS
    old = 'SHELF_LABELER = "products.legacy.backend.logic.labeler.widget_label"'
    path.write_text(path.read_text().replace(old, 'SHELF_LABELER = "posthog.api.listed_later.shelf_total"'))


def setting_names_another_model(repo: Path) -> None:
    """The setting that a foundation product's relation names its target by leaves the feature
    product for core: the ledger line of the relation goes stale in a file the commit does not
    stage, so the full check blocks."""
    write(repo, USER_SETTINGS, 'AUTH_USER_MODEL = "posthog.User"\n')


def dataclass_field(repo: Path) -> None:
    """A dataclass gains a field: its subclass in another file, which the commit does not stage,
    must link again."""
    path = repo / PARENT_RECORD
    path.write_text(path.read_text() + "    value: int\n")


def patched_registry(repo: Path) -> None:
    """A new test patches a product's workflow registry from outside the product."""
    write(
        repo,
        "posthog/test_registry.py",
        "import products.depot.backend.temporal as registry\n\n\n"
        "def test_patch(monkeypatch):\n    monkeypatch.setattr(registry, 'WORKFLOWS', [])\n",
    )


def moved_write(repo: Path) -> None:
    """The builder hands the record class to another `Config`, one with a metaclass: what the call
    writes onto the class changes, and only the propagation of writes carries that to the file
    that reads the class, which the commit does not stage."""
    path = repo / BUILDER
    path.write_text(path.read_text().replace("posthog.records", "posthog.other_records"))


@dataclass(frozen=True)
class Edit:
    """One staged edit of the ledgered model tree: the full check's exit, and the mode the quick
    check takes for it (a quick check that hands every commit off would prove nothing)."""

    change: Callable[[Path], None]
    exit_code: int
    mode: str


EDITS = {
    "body": Edit(body, 0, "quick"),
    "new import": Edit(one_finding, 1, "quick"),
    "rename and new import": Edit(rename, 1, "full"),
    "stale ledger line": Edit(stale, 1, "quick"),
    "import into a ledgered file": Edit(bad_import, 1, "quick"),
    "dynamic load": Edit(loader, 2, "quick"),
    "renamed export": Edit(renamed_export, 0, "quick"),
    "setting value": Edit(setting_value, 0, "first-run"),
    "loaded setting off its target": Edit(loaded_setting_off_its_target, 1, "first-run"),
    "setting names another model": Edit(setting_names_another_model, 1, "first-run"),
    "dataclass field": Edit(dataclass_field, 0, "quick"),
    "a test patches a registry": Edit(patched_registry, 1, "quick"),
    "a write moves": Edit(moved_write, 0, "quick"),
}


class StagedChecks(Check):
    """On the ledgered model tree, a first run builds the index and stores its root; then each
    edit of `EDITS`, staged in its own worktree, is checked with every hash seed times one and
    four threads, three ways, each on its own copy of the first run's stores:
    - the hook with the stores off: the full check, which decides;
    - the hook with the stores on: the quick check, whose exit and blocking rows must equal it;
    - a hand-off with the oracle on: it must link from the first run's root, the oracle must find
      no graph difference, and its exit, output and JSON must equal it;
    - a hand-off past the bound: the root is out of reach, so it must link cold, and its exit,
      output and JSON must equal it. It reuses pack outputs through item frames, not the first
      run's subscriptions: its pack memo keeps none, and it runs fewer pack items than the first
      run."""

    name = "staged checks (model repository)"

    def run(self, context: Context) -> list[Outcome]:
        self.work = context.scratch / "staged"
        log = context.log("staged")
        root = context.root
        self.runner = HookRunner(context, context.python, root, "stub", log, {"PYTHONPATH": f"{root}:{root / 'tests'}"})
        base = self.seed(context, log)
        filled = self.work / "fill" / "cache"
        filled.mkdir(parents=True)
        first = self.runner.run(base, "fill", HOOK, filled, {**STORES_ON, **seed_env(SEEDS[0], "4", "4")})
        if not first.mode().startswith("first-run"):
            raise RuntimeError(f"the first check took {first.mode()}, not a first run, see {log}")
        quick_wrong: list[str] = []
        partial_wrong: list[str] = []
        far_wrong: list[str] = []
        runs = 0
        for name, edit in EDITS.items():
            repo = self.work / name.replace(" ", "-") / "repo"
            git(base, "worktree", "add", "-q", "--detach", str(repo))
            edit.change(repo)
            git(repo, "add", "-A")
            for seed in SEEDS:
                for threads in THREADS:
                    runs += 1
                    label = f"{name.replace(' ', '-')}-seed{seed}-threads{threads}"
                    wrong = self.edit(repo, label, edit, filled, first.items, seed_env(seed, threads, threads))
                    quick_wrong.extend(f"{label}: {text}" for text in wrong[0])
                    partial_wrong.extend(f"{label}: {text}" for text in wrong[1])
                    far_wrong.extend(f"{label}: {text}" for text in wrong[2])
        edits = f"{len(EDITS)} edits x {len(SEEDS)} seeds x {', '.join(THREADS)} threads ({runs} configurations)"
        return [
            Outcome(
                "quick-check oracle (model repository)",
                not quick_wrong,
                "; ".join(quick_wrong[:3]) or f"{edits}: same exit and blocking rows as the full check",
            ),
            Outcome(
                "partial equals cold (model repository)",
                not partial_wrong,
                "; ".join(partial_wrong[:3])
                or f"{edits}: each hand-off linked from the root, no graph difference, same output as cold",
            ),
            Outcome(
                "hand-off past the bound equals cold (model repository)",
                not far_wrong,
                "; ".join(far_wrong[:3])
                or f"{edits}: each hand-off past the bound linked cold, kept no subscriptions, ran fewer pack items than the first run ({first.items}), same output as cold",
            ),
        ]

    def seed(self, context: Context, log: Path) -> Path:
        """The model tree without its failing claims, with a ledger written for it, committed."""
        base = self.work / "base"
        copy_tree(base)
        for product in FAILING_CLAIMS:
            (base / "products" / product / "turbo.json").unlink()
        write(base, "hoglint.exceptions.toml", "schema = 1\n")
        for path, text in RECORDS.items():
            write(base, path, text)
        root = context.root
        argv = [str(context.python), "-m", "prove.hook_run", str(self.work / "seed.stats.json"), HOOK, "stub"]
        argv += ["--repo", str(base), "check", "--write-ledger", "--record-growth"]
        env = {**context.env("staged", {"PYTHONPATH": f"{root}:{root / 'tests'}"}), **STORES_OFF}
        env["XDG_CACHE_HOME"] = str(self.work / "seed-cache")
        if context.run(log, argv, env) != 0:
            raise RuntimeError(f"could not write the model tree's ledger, see {log}")
        git(base, "add", "-A")
        git(base, "commit", "-qm", "seed ledger")
        return base

    def edit(
        self, repo: Path, label: str, edit: Edit, filled: Path, first_items: int, seeded: dict[str, str]
    ) -> tuple[list[str], list[str], list[str]]:
        """What the quick check and the two hand-offs got wrong on one staged edit, in one
        configuration. `first_items`: the pack items the first run ran."""
        folder = repo.parent / label
        folder.mkdir()
        full = self.runner.run(
            repo, f"{label}-full", HOOK, self.cache(folder, "full", filled), {**STORES_OFF, **seeded}
        )
        quick_wrong = []
        partial_wrong = []
        if full.code != edit.exit_code:
            quick_wrong.append(f"the full check exited {full.code}, expected {edit.exit_code}")
        quick = self.runner.run(
            repo, f"{label}-quick", HOOK, self.cache(folder, "quick", filled), {**STORES_ON, **seeded}
        )
        if not quick.mode().startswith(edit.mode + ":"):
            quick_wrong.append(f"the quick check took {quick.mode()}, expected {edit.mode}")
        if quick.blocking() != full.blocking():
            quick_wrong.append(f"exit or blocking rows differ: quick {quick.blocking()}, full {full.blocking()}")
        hand_off = self.runner.run(
            repo, f"{label}-hand-off", HAND_OFF, self.cache(folder, "hand-off", filled), {**STORES_ON, **seeded}
        )
        link = hand_off.root_link()
        if link:
            partial_wrong.append(link)
        if hand_off.verdict() != full.verdict():
            partial_wrong.append("exit, output or JSON differ from the cold run")
        far_wrong = []
        far = self.runner.run(
            repo, f"{label}-far-hand-off", FAR_HAND_OFF, self.cache(folder, "far", filled), {**STORES_ON, **seeded}
        )
        link = far.far_link(first_items)
        if link:
            far_wrong.append(link)
        if far.verdict() != full.verdict():
            far_wrong.append("exit, output or JSON differ from the cold run")
        return quick_wrong, partial_wrong, far_wrong

    @staticmethod
    def cache(folder: Path, name: str, filled: Path) -> Path:
        """A copy of the first run's stores. The full check gets one too: with the stores off it
        still reads HEAD's summary, which the first run stored, so all three see the same HEAD."""
        cache = folder / f"cache-{name}"
        clone(filled, cache)
        return cache
