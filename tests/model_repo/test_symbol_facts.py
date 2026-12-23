"""Layout checks of a registry read Python ancestry, even on a native graph."""

from __future__ import annotations

from pathlib import Path

import pytest

from hoglint.cli import Commands
from hoglint.config.model import RuleSpec
from hoglint.native.analysis import NativeAnalysis, NativeAnalysisResult
from hoglint.native.graph import NativeGraph, NativeSink
from hoglint.rules.engine import Engine
from hoglint.rules.entities import LayoutPrimitive
from native.require import native_module

from model_repo.harness import copy_tree, stub_site


def test_registry_reads_class_facts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native_module()
    repo = tmp_path / "repo"
    copy_tree(repo)
    work = tmp_path / "run"
    work.mkdir()
    commands = Commands(repo, work)
    try:
        with stub_site(), commands.stores.as_current():
            module = "products.catalog.backend.webhook_consumers"
            member = f"{module}.EntryWebhook"
            base = "posthog.ingress.contracts.WebhookConsumer"
            analyze = NativeAnalysis.run

            def with_registry(analysis: NativeAnalysis) -> NativeAnalysisResult:
                # Supply the fixture symbol before the graph is frozen for rules.
                result = analyze(analysis)
                NativeSink(result.graph).add_symbols({f"{module}.WEBHOOK_CONSUMERS": {"members": member}})
                return result

            monkeypatch.setattr(NativeAnalysis, "run", with_registry)
            inputs = commands.runner.inputs(repo, None, False, "", None, None, False, None)
            graph = commands.source.build(inputs.code_root, inputs.judged, False, "", inputs.packs)
            assert isinstance(graph, NativeGraph)
            engine = Engine(inputs.judged, graph, inputs.rules)
            ctx = engine.rule_context()
            facts = engine.labeler.facts
            assert facts.has(member)
            assert "class_maps" not in vars(facts)
            spec = RuleSpec("check-webhooks", "layout", registry=("webhook_consumers",))
            rule = LayoutPrimitive(ctx, spec)
            rule.check_registry(inputs.judged.registries["webhook_consumers"])
            assert not rule.pending
            assert not any(item.key.startswith(module + ".") for item in rule.run.incomplete)
            assert member in facts.ancestors.values
            assert "class_maps" in vars(facts)
            assert base in facts.ancestors(member)[0]
            assert member in facts.children[base]
            assert facts.decorators(f"{base}.consume") == ["abc.abstractmethod", "abc.abstractmethod"]
    finally:
        commands.snapshots.close()
