"""Layout checks of a registry read Python ancestry, even on a native graph."""

from __future__ import annotations

from pathlib import Path

from hoglint.cli import Commands
from hoglint.config.model import RuleSpec
from hoglint.native.graph import NativeGraph, NativeSink
from hoglint.rules.engine import Engine
from hoglint.rules.entities import LayoutPrimitive
from native.require import native_module

from model_repo.harness import copy_tree, stub_site


def test_registry_reads_class_facts(tmp_path: Path) -> None:
    native_module()
    repo = tmp_path / "repo"
    copy_tree(repo)
    work = tmp_path / "run"
    work.mkdir()
    commands = Commands(repo, work)
    try:
        with stub_site(), commands.stores.as_current():
            run = commands.runner.run(repo)
            assert isinstance(run.graph, NativeGraph)
            module = "products.catalog.backend.webhook_consumers"
            member = f"{module}.EntryWebhook"
            base = "posthog.ingress.contracts.WebhookConsumer"
            NativeSink(run.graph).add_symbols({f"{module}.WEBHOOK_CONSUMERS": {"members": member}})
            engine = Engine(run.config, run.graph, run.files_root)
            ctx = engine.rule_context()
            facts = engine.labeler.facts
            assert facts.has(member)
            assert "class_maps" not in vars(facts)
            spec = RuleSpec("check-webhooks", "layout", registry=("webhook_consumers",))
            rule = LayoutPrimitive(ctx, spec)
            rule.check_registry(run.config.registries["webhook_consumers"])
            assert not rule.pending
            assert not any(item.key.startswith(module + ".") for item in rule.run.incomplete)
            assert member in facts.ancestors.values
            assert "class_maps" in vars(facts)
            assert base in facts.ancestors(member)[0]
            assert member in facts.children[base]
            assert facts.decorators(f"{base}.consume") == ["abc.abstractmethod", "abc.abstractmethod"]
    finally:
        commands.snapshots.close()
