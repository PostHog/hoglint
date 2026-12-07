"""A pack that fails as a whole (it raises before or between its steps) on the model repository:
every rule that reads an edge kind the pack makes or refines is incomplete, never judged on a
graph without the pack's fields."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from hoglint.cli import Commands, Run
from hoglint.ledger.listing import WorktreeStatus
from hoglint.model import IncompleteCause
from hoglint.packs.django.config import DjangoPackConfig
from hoglint.packs.django.pack import DJANGO_PACK, DjangoPack, DjangoRun
from hoglint.packs.posthog.pack import POSTHOG_PACK
from hoglint.plugins import PackReader, PackSink
from native.require import native_module

from model_repo.harness import copy_tree, stub_site

# Reaches through settings modules, whose dotted paths the Django pack names by setting key.
REQUEST_PATH = "request-path"


def model_run(tmp_path: Path) -> Run:
    native_module()
    repo = tmp_path / "repo"
    copy_tree(repo)
    WorktreeStatus.taken.pop(repo.resolve(), None)
    (tmp_path / "work").mkdir()
    commands = Commands(repo, tmp_path / "work")
    try:
        with stub_site(), commands.stores.as_current():
            return commands.runner.run(repo)
    finally:
        commands.snapshots.close()


def test_a_rule_that_reads_a_kind_a_failed_pack_refines_is_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(self: DjangoPack, section: Mapping[str, Any], reader: PackReader, sink: PackSink, root: Path) -> None:
        raise RuntimeError("planted: the pack failed before its steps")

    monkeypatch.setattr(DjangoPack, "produce", fail)
    run = model_run(tmp_path)
    request_path = run.result.runs[REQUEST_PATH]
    assert len(request_path.findings.statuses()) == 0
    reasons = [item.reason for item in request_path.incomplete]
    assert any("producer django failed: RuntimeError: planted" in reason for reason in reasons), reasons


def test_a_healthy_run_judges_the_request_path(tmp_path: Path) -> None:
    run = model_run(tmp_path)
    request_path = run.result.runs[REQUEST_PATH]
    assert not [item for item in request_path.incomplete if item.cause is IncompleteCause.EXTRACTOR]
    assert len(request_path.findings.statuses()) > 0


def test_a_pack_declares_every_kind_its_steps_make_or_refine() -> None:
    # A failure of the whole pack marks the declared kinds; a step's own failure marks its own.
    unused: Any = None  # building the plan reads neither the reader nor the sink
    django_steps = DjangoRun(unused, DjangoPackConfig.from_section({}), Path("."), unused).plan().steps
    for step in django_steps:
        assert step.kinds <= DJANGO_PACK.edge_kinds | DJANGO_PACK.refined_kinds, step.name
    assert not POSTHOG_PACK.refined_kinds
