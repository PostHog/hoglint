"""Pack outputs as values: a step writes nothing, the plan applies what it returns. Folding the
kept outputs onto a fresh link of the same snapshot gives the graph of the run, step by step."""

from __future__ import annotations

from array import array
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import pytest

from core.support import Linked
from hoglint.core.harness import ProducerPlan, ProducerStep
from hoglint.core.memo import Made, edge_form
from hoglint.model import Edge
from hoglint.native.graph import NativeSink, edge_columns
from hoglint.packs.django.config import DjangoPackConfig
from hoglint.packs.django.pack import DjangoPack
from hoglint.packs.posthog.pack import PosthogPack
from hoglint.plugins import (
    Failed,
    PackOutput,
    PackServices,
    ProducerFailure,
    Refinement,
    Refinements,
    StagedRefinements,
    StepOutput,
    SymbolFacts,
)
from test_drives import repo as drives_repo
from test_native_uses import APPS, DJANGO, FIRST_PARTY, UNREADABLE, linked, views

KINDS = frozenset({"reference"})


class RecordingSink:
    """A sink that passes every call on and notes it, by method and producer, in order. It
    copies each staged batch before the link applies and empties it (`copied`), so a fold onto
    another link can apply the copy. It keeps every step's output a plan gives it (`kept`)."""

    def __init__(self, sink: NativeSink) -> None:
        self.sink = sink
        self.calls: list[tuple[str, str]] = []
        self.copied: dict[int, Refinements] = {}
        self.kept = PackOutput()

    def keep(self, output: StepOutput) -> None:
        self.kept.steps.append(output)

    def add_edges(self, producer: str, edges: Sequence[Edge], pack: str, items: Sequence[tuple[str, int]] = ()) -> None:
        self.calls.append(("add_edges", producer))
        self.sink.add_edges(producer, edges, pack, items)

    def refine(self, producer: str, kinds: frozenset[str], refinements: Refinements) -> None:
        self.calls.append(("refine", producer))
        self.sink.refine(producer, kinds, refinements)

    def refine_staged(self, producer: str, kinds: frozenset[str], staged: Any) -> None:
        self.calls.append(("refine_staged", producer))
        ids, shapes, details, attrs = self.sink.graph.link.staged_columns(staged)
        pairs = [tuple((key, value) for key, value in row) for row in attrs]
        self.copied[id(staged)] = Refinements(list(array("I", ids)), shapes, details, pairs)
        self.sink.refine_staged(producer, kinds, staged)

    def add_symbols(self, facts: Mapping[str, Mapping[str, str]], pack: str = "") -> None:
        self.calls.append(("add_symbols", ""))
        self.sink.add_symbols(facts, pack)

    def fail(self, producer: str, failure: ProducerFailure) -> None:
        self.calls.append(("fail", producer))
        self.sink.fail(producer, failure)


class FoldingSink(RecordingSink):
    """A sink for a fold onto another link: a staged batch applies as the copy the run made."""

    def __init__(self, sink: NativeSink, copied: dict[int, Refinements]) -> None:
        super().__init__(sink)
        self.copied = copied

    def refine_staged(self, producer: str, kinds: frozenset[str], staged: Any) -> None:
        self.calls.append(("refine_staged", producer))
        self.sink.refine(producer, kinds, self.copied[id(staged)])


@dataclass(frozen=True, slots=True)
class GraphView:
    """What a run leaves in a graph: every edge with its refined fields, in handle order, the
    repeated rows, the failed producers in order, and the symbol facts."""

    edges: list[tuple[object, ...]]
    repeats: dict[int, int]
    failed: list[tuple[str, ProducerFailure]]
    symbols: list[tuple[str, dict[str, str]]]

    @staticmethod
    def of(made: Linked) -> GraphView:
        graph = made.graph
        return GraphView(
            [edge_form(edge) for edge in graph.edges],
            dict(graph.repeats),
            list(graph.failed_producers.items()),
            [(name, dict(graph.symbols[name])) for name in graph.symbols],
        )


class Folded:
    """A run with its outputs kept, and the same outputs folded onto a fresh link."""

    def __init__(self, groups: Sequence[dict[str, dict]], first_party: tuple[str, ...] = FIRST_PARTY) -> None:
        self.groups = groups
        self.first_party = first_party
        self.run = self.link()
        self.live = RecordingSink(self.run.sink())

    @property
    def kept(self) -> PackOutput:
        """The outputs of the run so far: what its live sink kept."""
        return self.live.kept

    def link(self) -> Linked:
        return linked(*self.groups, first_party=self.first_party)

    def fold(self, steps: int | None = None) -> tuple[Linked, RecordingSink]:
        fresh = self.link()
        sink = FoldingSink(fresh.sink(), self.live.copied)
        PackOutput(self.kept.steps[:steps]).apply(sink)
        return fresh, sink


def test_the_kept_outputs_of_both_packs_fold_into_the_graph_of_the_run() -> None:
    folded = Folded([DJANGO, APPS, views(), UNREADABLE, drives_repo().records], (*FIRST_PARTY, "posthog", "products"))
    reader = folded.run.reader()
    config = DjangoPackConfig(settings_modules=("proj.settings",))
    DjangoPack.run(reader, config, folded.live, PackServices({}))
    PosthogPack.run(reader, folded.live)

    calls = [call for call, _ in folded.live.calls]
    assert {"add_edges", "refine_staged", "add_symbols"} <= set(calls)
    fresh, sink = folded.fold()
    assert sink.calls == folded.live.calls
    assert GraphView.of(fresh) == GraphView.of(folded.run)
    # The pack of an edge's address comes with the output, whatever sink applies it (D254).
    addressed = folded.run.graph.link.addressed_edges()
    packs = {origin for (origin, _, _, _), _ in addressed[folded.run.graph.link.core_count() :]}
    assert packs == {"django", "posthog"}
    assert fresh.graph.link.addressed_edges() == addressed


def test_each_step_folds_into_the_graph_the_run_had_after_it() -> None:
    folded = Folded([DJANGO, APPS, views(), UNREADABLE])
    reader = folded.run.reader()
    seen: list[tuple[int, GraphView]] = []

    class Watching(RecordingSink):
        def step_ended(self) -> None:
            seen.append((len(folded.kept.steps), GraphView.of(folded.run)))

    live = folded.live = Watching(folded.run.sink())
    DjangoPack.run(reader, DjangoPackConfig(settings_modules=("proj.settings",)), live, PackServices({}))

    assert len(seen) == len(folded.kept.steps)
    for steps, view in seen:
        fresh, _ = folded.fold(steps)
        assert GraphView.of(fresh) == view, folded.kept.steps[steps - 1].producer


def plan_steps(made: Linked) -> list[ProducerStep]:
    """A partial failure, a repeated edge object, a refinement batch another producer set
    apart, a step that raises and a step that needs it."""
    use = next(edge for edge in made.graph.by_kind("reference") if not edge.shape)

    def edge_by(producer: str) -> Edge:
        return Edge(
            kind="reference",
            site=use.site,
            surface=use.surface,
            targets=use.targets,
            resolution=use.resolution,
            contexts=use.contexts,
            producer=producer,
        )

    def twins() -> list[Made]:
        twin = edge_by("test.twin@1")
        return [twin, twin, Failed(ProducerFailure("one item unread", KINDS))]

    def shape() -> list[Made]:
        return [Refinement(use.handle, "first")]

    def reshape() -> list[Made]:
        return [edge_by("test.reshape@1"), Refinement(use.handle, "second")]

    def broken() -> list[Made]:
        raise RuntimeError("planted")

    return [
        ProducerStep("test.twin@1", KINDS, twins),
        ProducerStep("test.shape@1", KINDS, shape, ("test.twin@1",)),
        ProducerStep("test.reshape@1", KINDS, reshape),
        ProducerStep("test.broken@1", KINDS, broken),
        ProducerStep("test.after@1", KINDS, shape, ("test.broken@1",)),
    ]


def test_partial_failures_repeats_and_conflicts_fold_like_the_run() -> None:
    folded = Folded([DJANGO, APPS, views()])
    ProducerPlan(plan_steps(folded.run), "test").run(folded.live)

    failed = {name: failure.reason for name, failure in folded.run.graph.failed_producers.items()}
    assert failed["test.twin@1"] == "one item unread"
    assert "test.shape@1" not in failed  # a partial failure fails no step that needs it
    assert failed["test.reshape@1"].startswith("sets shape of edge ")
    assert failed["test.broken@1"] == "RuntimeError: planted"
    assert failed["test.after@1"] == "test.broken@1 failed"
    assert folded.run.graph.repeats  # the twin's first row points at its last
    reshaped = [edge for edge in folded.run.graph.edges if edge.producer == "test.reshape@1"]
    assert len(reshaped) == 1  # the step's edges count though its refinements were refused

    fresh, sink = folded.fold()
    assert sink.calls == folded.live.calls
    assert GraphView.of(fresh) == GraphView.of(folded.run)


def test_a_staged_batch_applies_once() -> None:
    folded = Folded([DJANGO, APPS, views()])
    DjangoPack.run(
        folded.run.reader(),
        DjangoPackConfig(settings_modules=("proj.settings",)),
        folded.live,
        PackServices({}),
    )
    staged = [(step, note) for step in folded.kept.steps for note in step.notes if isinstance(note, StagedRefinements)]
    assert len(staged) == 1
    step, note = staged[0]
    with pytest.raises(ValueError, match=r"the staged refinements of django\.uses@1 were applied before"):
        folded.run.sink().refine_staged(step.producer, step.kinds, note.staged)


class RefusingSymbols(RecordingSink):
    """A sink whose symbol writes raise, as a link that refuses a note would."""

    def add_symbols(self, facts: Mapping[str, Mapping[str, str]], pack: str = "") -> None:
        self.calls.append(("add_symbols", ""))
        raise RuntimeError("symbols refused")


def test_a_note_that_raises_as_it_applies_fails_its_step_and_later_steps_run() -> None:
    folded = Folded([DJANGO, APPS, views()])
    folded.live = RefusingSymbols(folded.run.sink())
    use = next(edge for edge in folded.run.graph.by_kind("reference") if not edge.shape)

    def symbols() -> list[Made]:
        return [SymbolFacts({"proj.models.Thing": {"django.model": "proj.Thing"}})]

    def later() -> list[Made]:
        return [Refinement(use.handle, "later")]

    steps = [
        ProducerStep("test.symbols@1", KINDS, symbols),
        ProducerStep("test.needs@1", KINDS, later, ("test.symbols@1",)),
        ProducerStep("test.later@1", KINDS, later),
    ]
    ProducerPlan(steps, "test").run(folded.live)

    failed = {name: failure.reason for name, failure in folded.run.graph.failed_producers.items()}
    assert failed == {"test.symbols@1": "RuntimeError: symbols refused", "test.needs@1": "test.symbols@1 failed"}
    assert folded.run.graph.edges[use.handle].shape == "later"  # the step after it still ran
    fresh, _ = folded.fold()
    assert GraphView.of(fresh) == GraphView.of(folded.run)


def test_a_note_type_the_fold_does_not_know_raises() -> None:
    folded = Folded([DJANGO, APPS, views()])
    output = StepOutput("test.odd@1", KINDS, "test", (object(),))  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match=r"test\.odd@1 made a note no sink applies: object"):
        output.apply(folded.live)


def test_a_step_that_makes_an_output_no_sink_applies_fails() -> None:
    folded = Folded([DJANGO, APPS, views()])

    def odd() -> list[Made]:
        return [object()]  # ty: ignore[invalid-return-type]

    ProducerPlan([ProducerStep("test.odd@1", KINDS, odd)], "test").run(folded.live)
    failed = folded.run.graph.failed_producers["test.odd@1"]
    assert failed.reason == "TypeError: test.odd@1 made an output no sink applies: object"


def test_a_plan_names_its_pack() -> None:
    """A plan with no pack would give its edges addresses no pack can name (D254)."""
    with pytest.raises(TypeError, match="pack"):
        ProducerPlan([])  # ty: ignore[missing-argument]


def test_the_native_link_takes_no_edges_without_their_pack() -> None:
    """A direct `add_edges` call would write pack "" as well: the link takes no default."""
    link = linked().link
    with pytest.raises(TypeError, match=r"pack.*items"):
        link.add_edges(*edge_columns([]))
