"""Edge identity by provenance address (D254): a core edge is (file, pass, ordinal), a pack edge
(pack, step, item, ordinal), each with the digest of its row as the producer made it. Within one
link no two edges share an address, and two builds of one tree give every address
the same row."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from hoglint.native.graph import NativeGraph
from model_repo.test_group_edges import model_run

from native.require import native_module

PASSES = {
    "imports",
    "references",
    "read_classes",
    "stores",
    "values",
    "void_iter_reads",
    "sequences",
    "declarations",
    "strings",
    "dynamic_imports",
    "registry_calls",
    "limit_sites",
    "unparsed",
}


def test_no_two_edges_of_the_model_repository_share_an_address(tmp_path: Path) -> None:
    native_module()
    run = model_run(tmp_path, "first")
    assert isinstance(run.graph, NativeGraph)
    link = run.graph.link
    addressed = link.addressed_edges()
    assert len(addressed) == len(run.graph.edges)

    counts = Counter(address for address, _ in addressed)
    assert [address for address, count in counts.items() if count > 1] == []
    assert link.address_summary()[:2] == (len(addressed), 0)

    core = addressed[: link.core_count()]
    pack = addressed[link.core_count() :]
    assert {origin for (origin, _, _, _), _ in core} == {"core"}
    assert {stage for (_, stage, _, _), _ in core} <= PASSES
    # Each pack edge names its pack and step, and the edges of a step that runs as items name
    # the item that made them.
    assert {origin for (origin, _, _, _), _ in pack} == {"django", "posthog"}
    assert all(step.startswith(f"{origin}.") for (origin, step, _, _), _ in pack)
    assert any(item for (_, _, item, _), _ in pack)

    # Another build of the same tree gives every edge the same address and row.
    again = model_run(tmp_path, "second")
    assert again.graph.link.addressed_edges() == addressed
