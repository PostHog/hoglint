"""How producers run: one item that fails is an unknown edge, one producer that fails is a
`failed_producers` entry with the edge kinds it would have made. Never a crash, never silence."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass

from hoglint.core.memo import NULL_TRACER, ItemOutput, ItemRun, Items, Made, Output, PackMemo, StepItems, Tracer
from hoglint.core.postings import Scopes, indexed
from hoglint.core.sites import FileScope
from hoglint.core.work import scope_step, visit_scopes
from hoglint.model import Context, Edge, Resolution, Site
from hoglint.plugins import (
    Failed,
    Note,
    PackReader,
    PackSink,
    ProducerFailure,
    Refinement,
    Refinements,
    StagedRefinements,
    StepOutput,
    SymbolFacts,
)

PRODUCER_ERROR = "producer-error"


def failure_text(error: Exception) -> str:
    return f"{type(error).__name__}: {error}"


def failure_text_edge(kind: str, producer: str, site: Site, contexts: frozenset[Context], text: str) -> Edge:
    """One item a producer could not read, with its error worded (`failure_text`): unknown on that
    item, while the other items still count."""
    return Edge(
        kind=kind,
        site=site,
        surface="",
        targets=(),
        resolution=Resolution.UNRESOLVED,
        contexts=contexts,
        producer=producer,
        attrs=(("reason", PRODUCER_ERROR), ("error", text)),
    )


def failure_edge(kind: str, producer: str, site: Site, contexts: frozenset[Context], error: Exception) -> Edge:
    """One item a producer could not read: unknown on that item, while the other items still count."""
    return failure_text_edge(kind, producer, site, contexts, failure_text(error))


# Made is what a producer makes per item: edges, or edges and refinements.
def each_item[Item, Made: (Edge, Output)](
    items: Iterable[Item],
    edges_for: Callable[[Item], Iterable[Made]],
    on_error: Callable[[Item, Exception], Edge],
) -> list[Made]:
    """What every item makes; an item that raises gives its `on_error` edge instead."""
    out: list[Made] = []
    for item in items:
        try:
            out.extend(edges_for(item))
        except Exception as error:  # noqa: BLE001 - one unreadable item is unknown, the others still count
            out.append(on_error(item, error))
    return out


class FileItems(Items):
    """A base for a step that runs as one item per file, keyed by path. An item notes the read of
    its file, then `file_item` makes its output; `each_file` runs one file's edges, and a file that
    raises makes its `failure` edge instead, so a step that uses it gives one."""

    def __init__(
        self,
        reader: PackReader,
        files: list[FileScope],
        failure: Callable[[FileScope, Exception], Edge] | None = None,
    ) -> None:
        self.reader = reader
        self.files = indexed(files)
        self.posting = files
        self.failure = failure

    def keys(self) -> list[str]:
        return list(self.files)

    def scopes(self, keys: Sequence[str]) -> list[FileScope]:
        if isinstance(self.posting, Scopes) and list(self.files) == keys:
            return self.posting
        visit_scopes(len(keys))
        return [self.files[key] for key in keys]

    def run_item(self, key: str) -> ItemOutput:
        visit_scopes(1)
        scope = self.files[key]
        self.reader.note_file(scope)
        return self.file_item(scope)

    def file_item(self, scope: FileScope) -> ItemOutput:
        raise NotImplementedError

    def each_file(self, scope: FileScope, edges_for: Callable[[FileScope], Iterable[Output]]) -> ItemOutput:
        assert self.failure is not None
        return ItemOutput(each_item([scope], edges_for, self.failure))


@dataclass(frozen=True, slots=True)
class ProducerStep:
    """One producer: its id (also the `producer` of its edges), the edge kinds it makes or
    refines, the steps it needs, and the call that makes its edges and refinements.

    `kinds` names the kinds a failure leaves incomplete in every rule that reads them: the kinds
    of the edges it makes, and those of the edges it refines.

    A step may also run as items (`items`, see hoglint/core/memo.py): its output is then what
    `run` makes, if it has a `run`, followed by its items' output. `stored` says whether the memo keeps its items:
    a step whose items cost less to run than to check runs them every time, outside the tracer's frames.

    A step writes nothing: a partial failure, symbol facts and staged refinements are values
    in its output too (`hoglint.plugins.Note`), and the plan applies them."""

    name: str
    kinds: frozenset[str]
    run: Callable[[], Iterable[Made]] | None = None
    after: tuple[str, ...] = ()
    items: Callable[[], StepItems] | None = None
    stored: bool = True

    def __post_init__(self) -> None:
        if self.run is None and self.items is None:
            raise ValueError(f"producer step {self.name} has neither a run nor items")


class ProducerPlan:
    """Runs steps in order into a sink: each step's output is a value (`StepOutput`), applied
    before the next step runs, as the next step may read it. A step that raises is failed, and
    so is every step after it that needs it. A step may also record a partial failure (`Failed`)
    and return its output; the steps that need it still run.

    A step runs inside a frame of the reader's tracer, so what it computes outside its items has
    its reads noted too (`TracedMemo`); with a memo each item runs in a frame of its own. A step
    whose items are not stored runs in no frame, unless the memo counts its reads (stats): no
    check ever reads what it would note, and noting digests every answer."""

    def __init__(self, steps: Iterable[ProducerStep], pack: str) -> None:
        self.steps = list(steps)
        # The pack whose steps these are: each output carries it to the sink (D254). No default:
        # an edge with no pack would get an address no pack can name.
        self.pack = pack

    @staticmethod
    def outputs(step: ProducerStep, memo: PackMemo | None) -> list[tuple[str, list[Made]]]:
        """The step's output by item: what `run` makes under no item (""), then its items'."""
        with scope_step(step.name):
            return ProducerPlan.collect(step, memo)

    @staticmethod
    def collect(step: ProducerStep, memo: PackMemo | None) -> list[tuple[str, list[Made]]]:
        output = [("", list(step.run()))] if step.run is not None else []
        if step.items is None:
            return output
        if memo is None:
            output.extend(ItemRun(step.items(), None).keyed_outputs())
            return output
        step_memo = memo.step(step.name, step.stored)
        output.extend(ItemRun(step.items(), step_memo).keyed_outputs())
        memo.end_step(step_memo)
        return output

    @staticmethod
    def frame(step: ProducerStep, tracer: Tracer, memo: PackMemo | None) -> AbstractContextManager[None]:
        if memo is not None and not step.stored and not memo.stats_path:
            return nullcontext()
        return tracer.step(step.name)

    def step_output(self, step: ProducerStep, keyed: list[tuple[str, list[Made]]]) -> StepOutput:
        """What a step made, sorted into its notes, edges and refinements, each in order. An item
        of any other type raises: no sink would apply it. The (item, edges) runs say which item
        made each edge, in order: an edge's item is part of its address (D254)."""
        notes: list[Note] = []
        edges: list[Edge] = []
        refinements = Refinements()
        runs: list[tuple[str, int]] = []
        for key, items in keyed:
            before = len(edges)
            for item in items:
                match item:
                    case Edge():
                        edges.append(item)
                    case Refinement():
                        refinements.add(item.handle, item.shape, item.shape_detail, item.attrs)
                    case Refinements():
                        refinements.extend(item)
                    case Failed() | SymbolFacts() | StagedRefinements():
                        notes.append(item)
                    case _:
                        raise TypeError(f"{step.name} made an output no sink applies: {type(item).__name__}")
            if len(edges) > before:
                runs.append((key, len(edges) - before))
        return StepOutput(step.name, step.kinds, self.pack, tuple(notes), edges, refinements, items=tuple(runs))

    def run_step(self, step: ProducerStep, tracer: Tracer, memo: PackMemo | None) -> StepOutput:
        """One step's output; only a `failure` when it raised or made an output no sink applies."""
        try:
            with ProducerPlan.frame(step, tracer, memo):
                made = ProducerPlan.outputs(step, memo)
            return self.step_output(step, made)
        except Exception as error:  # noqa: BLE001 - a failed producer makes its rules incomplete, never clean
            return StepOutput(
                step.name, step.kinds, self.pack, failure=ProducerFailure(failure_text(error), step.kinds)
            )

    @staticmethod
    def applied(output: StepOutput, sink: PackSink) -> StepOutput:
        """Applies one step's output; a note that raises as it applies fails the step, as a
        write the step made itself did, and the output then keeps the notes applied before it."""
        if output.failure is not None:
            output.apply(sink)
            return output
        done: list[Note] = []
        try:
            for note in output.notes:
                output.apply_note(note, sink)
                done.append(note)
        except Exception as error:  # noqa: BLE001 - a failed producer makes its rules incomplete, never clean
            failure = ProducerFailure(failure_text(error), output.kinds)
            sink.fail(output.producer, failure)
            return StepOutput(output.producer, output.kinds, output.pack, tuple(done), failure=failure)
        output.apply_batches(sink)
        return output

    def run_one(
        self,
        step: ProducerStep,
        sink: PackSink,
        broken: set[str],
        tracer: Tracer,
        memo: PackMemo | None,
    ) -> bool:
        """One step into the sink; whether it ran (its dependencies held). Its output is freed on
        return, before the next step runs, unless the sink keeps it (`keep`, a test's sink)."""
        missing = next((dep for dep in step.after if dep in broken), None)
        if missing is not None:
            failure = ProducerFailure(f"{missing} failed", step.kinds)
            output = StepOutput(step.name, step.kinds, self.pack, failure=failure)
        else:
            output = self.run_step(step, tracer, memo)
        output = self.applied(output, sink)
        if output.failure is not None:
            broken.add(step.name)
        keep = getattr(sink, "keep", None)
        if keep is not None:
            keep(output)
        return missing is None

    def run(self, sink: PackSink, reader: PackReader | None = None) -> None:
        """Runs the steps with the tracer and memo of the pack reader; core producers have none."""
        tracer = reader.tracer if reader is not None else NULL_TRACER
        memo = reader.memo if reader is not None else None
        broken: set[str] = set()
        for step in self.steps:
            if not self.run_one(step, sink, broken, tracer, memo):
                continue
            # A sink may drop what the step read (the native engine's decoded records), so the
            # next step does not start on top of it.
            step_ended = getattr(sink, "step_ended", None)
            if step_ended is not None:
                step_ended()
