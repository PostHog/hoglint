"""The group edges a summary lists (`group_triples`, walked by `Link.group_edges`) on the model
repository. The expected triples are read from the sources of two products, `shelf` and
`batch_exports`: one triple per (source group, target group, kind, contexts), none inside a
group and none to the standard library."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from hoglint.cli import Commands
from hoglint.ledger.scan import group_triples
from hoglint.native import source as native_source
from hoglint.native.graph import NativeGraph
from native.require import native_module

from model_repo.harness import copy_tree, stub_site

# products/shelf: `@frozen` from posthog.dataclasses on its facade contract, imports of
# posthog.dataclasses and of products.inventory's stock logic; its imports of its own modules and
# of collections and dataclasses make none.
SHELF = {
    ("shelf", "core", "decorate", "prod"),
    ("shelf", "core", "import", "prod"),
    ("shelf", "inventory", "import", "prod"),
}
# products/batch_exports/backend/sql.py: imports catalog's EntryInfo and names it at module level.
BATCH_EXPORTS = {
    ("batch_exports", "catalog", "import", "prod"),
    ("batch_exports", "catalog", "reference", "prod"),
}


def from_group(triples: set[tuple[str, str, str, str]], group: str) -> set[tuple[str, str, str, str]]:
    return {triple for triple in triples if triple[0] == group}


class OutsideEdge:
    """`run_packs` that then adds, as a pack would, an import edge sited in `vendor.models`, a
    module that is not a graph module, as the Django pack does in a third-party model module."""

    def __init__(self) -> None:
        self.run_packs = native_source.run_packs

    def __call__(self, packs: Any, reader: Any, sink: Any, policies: Any, store: Any = None) -> None:
        self.run_packs(packs, reader, sink, policies, store)
        crossing = next(edge for edge in sink.graph.edges if edge.kind == "import" and edge.targets)
        outside = dataclasses.replace(crossing, site=dataclasses.replace(crossing.site, module="vendor.models"))
        sink.add_edges("test@1", [outside], "test")


def model_run(tmp_path: Path, name: str, run_packs: Any = None) -> Any:
    repo = tmp_path / name / "repo"
    copy_tree(repo)
    (tmp_path / name / "work").mkdir()
    with pytest.MonkeyPatch.context() as patch, stub_site():
        patch.setenv("XDG_CACHE_HOME", str(tmp_path / name / "cache"))
        if run_packs is not None:
            patch.setattr(native_source, "run_packs", run_packs)
        commands = Commands(repo, tmp_path / name / "work", memo=False)
        return commands.runner.run(repo)


def test_the_link_lists_the_group_edges_the_sources_hold(tmp_path: Path) -> None:
    native_module()
    run = model_run(tmp_path, "plain")
    assert isinstance(run.graph, NativeGraph)
    triples = group_triples(run.result, run.graph)
    assert from_group(triples, "shelf") == SHELF
    assert from_group(triples, "batch_exports") == BATCH_EXPORTS
    assert ("reports", "shelf", "import", "prod") in triples
    assert all(src != dst for src, dst, _, _ in triples)

    # A pack can site an edge in a module that is not a graph module. It has no group, so it adds
    # no triple, and the walk does not fail. Packs write before the rules freeze the link (D253).
    outside = model_run(tmp_path, "outside", OutsideEdge())
    assert isinstance(outside.graph, NativeGraph)
    assert "vendor.models" in outside.graph.link.edge_modules()
    assert group_triples(outside.result, outside.graph) == triples
