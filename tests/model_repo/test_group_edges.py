"""The group edges a summary lists (`group_triples`): the link's walk equals its Python twin on
the model repository, also with an edge sited outside the graph's modules, as the Django pack
sites one in a third-party model module."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from hoglint.cli import Commands
from hoglint.ledger.scan import group_triples, python_group_triples
from hoglint.native.graph import NativeGraph
from native.require import native_module

from model_repo.harness import copy_tree, stub_site


def test_the_link_lists_the_group_edges_its_python_twin_lists(tmp_path: Path) -> None:
    native_module()
    repo = tmp_path / "repo"
    copy_tree(repo)
    (tmp_path / "work").mkdir()
    with pytest.MonkeyPatch.context() as patch, stub_site():
        patch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
        commands = Commands(repo, tmp_path / "work", memo=False)
        run = commands.runner.run(repo)
    assert isinstance(run.graph, NativeGraph)
    native = group_triples(run.result, run.graph)
    assert len(native) > 50
    assert {context for _, _, _, context in native} > {"prod"}
    assert native == python_group_triples(run.result, run.graph, run.config.roles.group)
    crossing = next(edge for edge in run.graph.edges if edge.kind == "import" and edge.targets)
    outside = dataclasses.replace(crossing, site=dataclasses.replace(crossing.site, module="vendor.models"))
    run.graph.extend([outside])
    assert "vendor.models" in run.graph.link.edge_modules()
    assert group_triples(run.result, run.graph) == python_group_triples(run.result, run.graph, run.config.roles.group)
