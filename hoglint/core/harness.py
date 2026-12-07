"""How producers run: one item that fails is an unknown edge, one producer that fails is a
`failed_producers` entry with the edge kinds it would have made. Never a crash, never silence."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass

from hoglint.core.memo import NULL_TRACER, ItemOutput, ItemRun, Items, Output, PackMemo, StepItems, Tracer
from hoglint.core.sites import FileScope
from hoglint.model import Context, Edge, Resolution, Site
from hoglint.plugins import PackReader, PackSink, ProducerFailure, Refinements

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
        self.files = {scope.path: scope for scope in files}
        self.failure = failure

    def keys(self) -> list[str]:
        return list(self.files)

    def scopes(self, keys: Sequence[str]) -> list[FileScope]:
        return [self.files[key] for key in keys]

    def run_item(self, key: str) -> ItemOutput:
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
    a step whose items cost less to run than to check runs them every time, outside the tracer's frames."""

    name: str
    kinds: frozenset[str]
    run: Callable[[], Iterable[Output]] | None = None
    after: tuple[str, ...] = ()
    items: Callable[[], StepItems] | None = None
    stored: bool = True

    def __post_init__(self) -> None:
        if self.run is None and self.items is None:
            raise ValueError(f"producer step {self.name} has neither a run nor items")


class ProducerPlan:
    """Runs steps in order into a sink: each step's edges as one batch, its refinements as
    another. A step that raises is failed, and so is every step after it that needs it. A step
    may also record a partial failure itself and return its output; the steps that need it
    still run.

    A step runs inside a frame of the reader's tracer, so what it computes outside its items has
    its reads noted too (`TracedMemo`); with a memo each item runs in a frame of its own. A step
    whose items are not stored runs in no frame, unless the memo counts its reads (stats): no
    check ever reads what it would note, and noting digests every answer."""

    def __init__(self, steps: Iterable[ProducerStep]) -> None:
        self.steps = list(steps)

    @staticmethod
    def outputs(step: ProducerStep, memo: PackMemo | None) -> list[Output]:
        output = list(step.run()) if step.run is not None else []
        if step.items is None:
            return output
        if memo is None:
            output.extend(ItemRun(step.items(), None).outputs())
            return output
        step_memo = memo.step(step.name, step.stored)
        output.extend(ItemRun(step.items(), step_memo).outputs())
        memo.end_step(step_memo)
        return output

    @staticmethod
    def frame(step: ProducerStep, tracer: Tracer, memo: PackMemo | None) -> AbstractContextManager[None]:
        if memo is not None and not step.stored and not memo.stats_path:
            return nullcontext()
        return tracer.step(step.name)

    @staticmethod
    def run_step(step: ProducerStep, sink: PackSink, tracer: Tracer, memo: PackMemo | None) -> bool:
        """One step into the sink; False when it raised. Its output is freed on return."""
        try:
            with ProducerPlan.frame(step, tracer, memo):
                output = ProducerPlan.outputs(step, memo)
        except Exception as error:  # noqa: BLE001 - a failed producer makes its rules incomplete, never clean
            sink.fail(step.name, ProducerFailure(failure_text(error), step.kinds))
            return False
        edges = [item for item in output if isinstance(item, Edge)]
        refinements = Refinements.of(output)
        if edges:
            sink.add_edges(step.name, edges)
        if refinements:
            sink.refine(step.name, step.kinds, refinements)
        return True

    def run(self, sink: PackSink, reader: PackReader | None = None) -> None:
        """Runs the steps with the tracer and memo of the pack reader; core producers have none."""
        tracer = reader.tracer if reader is not None else NULL_TRACER
        memo = reader.memo if reader is not None else None
        broken: set[str] = set()
        for step in self.steps:
            missing = next((dep for dep in step.after if dep in broken), None)
            if missing is not None:
                broken.add(step.name)
                sink.fail(step.name, ProducerFailure(f"{missing} failed", step.kinds))
                continue
            if not self.run_step(step, sink, tracer, memo):
                broken.add(step.name)
            # A sink may drop what the step read (the native engine's decoded records), so the
            # next step does not start on top of it.
            step_ended = getattr(sink, "step_ended", None)
            if step_ended is not None:
                step_ended()
