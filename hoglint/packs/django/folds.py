"""Store the read sets of Django's cross-file folds with their ordered results."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

from hoglint.core.harness import Output
from hoglint.core.memo import ItemOutput, Items, Made, TracedQuery, decode_outputs, encode_outputs
from hoglint.core.postings import Scopes, matching
from hoglint.core.reader import BuildReader, CallSites
from hoglint.model import Edge
from hoglint.packs.django.loaders import AUTODISCOVER_TASKS, MENTIONS, TaskLoads
from hoglint.plugins import Failed, ProducerFailure, Refinement

if TYPE_CHECKING:
    from hoglint.packs.django.pack import DjangoRun


class Loads(Items):
    def __init__(self, run: DjangoRun) -> None:
        self.run = run
        assert run.apps is not None
        tasks = TaskLoads(run.reader, run.apps)
        files = tasks.files()
        # The first call or mention can be in a previously empty file.
        # Enumerate candidates before checking the saved fold.
        if isinstance(files, Scopes) and isinstance(run.reader, BuildReader):
            ids = run.reader.queries.link.files_with_rows(MENTIONS)
            paths = {files.by_file[i].path for i in ids if i in files.by_file}
            paths.update(CallSites(run.reader, files, (AUTODISCOVER_TASKS,)).positions)
            paths.update(s.path for s, _ in run.reader.importing([AUTODISCOVER_TASKS]))
            files = matching(files, paths, paths=True)
        self.files = files
        self.members = TracedQuery(
            run.reader.tracer, "django.load-files", lambda _: [s.path for s in files], plain=True
        )
        self.members.answer_reads()
        self.out: list[Made] = []

    def keys(self) -> list[str]:
        return ["loads"]

    def run_item(self, key: str) -> ItemOutput:
        self.members.note(key)
        for scope in self.files:
            self.run.reader.note_file(scope)
        made = self.run.load_edges(self.files)
        return ItemOutput(
            [],
            [
                encode_outputs([e for e in made if isinstance(e, Edge)]),
                [f.failure.reason for f in made if isinstance(f, Failed)],
                sorted(self.run.task_modules),
            ],
        )

    def take(self, key: str, data: Any) -> None:
        edges, failures, tasks = data
        self.run.task_modules = set(tasks)
        self.out.extend(decode_outputs(edges))
        self.out.extend(Failed(ProducerFailure(reason, frozenset({"loads"}))) for reason in failures)

    def finish(self) -> Iterable[Made]:
        return self.out


class Claims(Items):
    """Each fold asks one ordered edge query. Persist the positions of
    its claims and resolve them in the current answer before applying.
    """

    def __init__(self, run: DjangoRun, produce: Callable[[], list[Refinement]]) -> None:
        self.produce = produce
        self.reader = run.reader
        self.out: list[Output] = []
        self.tasks = TracedQuery(
            run.reader.tracer, "django.task-modules", lambda _: sorted(run.task_modules), plain=True
        )
        self.tasks.answer_reads()
        self.auto = produce == run.autodiscovered_imports
        if isinstance(self.reader, BuildReader):
            self.reader.track_batch()

    def keys(self) -> list[str]:
        return ["claims"]

    def run_item(self, key: str) -> ItemOutput:
        if self.auto:
            self.tasks.note(key)
        claims = self.produce()
        if not isinstance(self.reader, BuildReader):
            self.out.extend(claims)
            return ItemOutput([], [])
        positions = {e.handle: i for i, e in enumerate(self.reader.batch)}
        return ItemOutput([], [[positions[r.handle], r.shape, r.shape_detail, r.attrs] for r in claims])

    def take(self, key: str, data: Any) -> None:
        if isinstance(self.reader, BuildReader):
            self.out.extend(
                Refinement(self.reader.batch[i].handle, shape, detail, tuple((k, v) for k, v in attrs))
                for i, shape, detail, attrs in data
            )

    def finish(self) -> Iterable[Output]:
        return self.out
