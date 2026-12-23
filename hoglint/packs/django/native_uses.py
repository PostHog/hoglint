"""`django.uses`: the link judges every use and refines its edge (D49), with no Python object per
use. The aggregate edges and the failure edges stay here: there are few.

Core makes one `reference` edge per use site, with its use position. The link reads those whose
target is a model, refines each with its Django shape, and follows locals the use flows into
(`qs = M.objects.filter(); qs.update()`), which only the derived rows of those files show. The
core edge stays the one edge of the use. A file the link cannot read fails whole, and the link
words that failure (D169).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from hoglint.core.harness import FileItems, failure_text_edge
from hoglint.core.memo import ItemOutput, PerFileRead
from hoglint.core.postings import Scopes
from hoglint.core.reader import BuildReader
from hoglint.core.sites import FileScope
from hoglint.core.work import count
from hoglint.model import Edge, Resolution
from hoglint.packs.django.models import ModelRegistry
from hoglint.packs.django.shapes import VOCABULARY
from hoglint.packs.django.uses import USES_PRODUCER
from hoglint.plugins import AttributeUse, PackReader, StagedRefinements
from hoglint.rules.rule_store import RuleImage


def file_id(scope: FileScope) -> int:
    record: Any = scope.record
    return record.file


class NativeUses(FileItems):
    """Runs `django.uses` in the link of a native reader."""

    def __init__(self, reader: PackReader, registry: ModelRegistry, files: list[FileScope]) -> None:
        assert isinstance(reader, BuildReader)
        self.link = reader.queries.link
        self.models = [(m.module, m.symbol) for m in registry.models]
        self.all_files = files
        self.aggregates = {s.path: found for s, found in reader.uses_to(files, registry.models)}
        ids = files.ids if isinstance(files, Scopes) else [file_id(s) for s in files]
        image = RuleImage(b"django.use-sites", [-32], reader.queries.images)
        self.sites = self.link.use_sites(ids, self.models, reader.queries.base, image.read())
        count("use_site_hits", self.sites.reused)
        if image.verify and self.sites.inputs() != self.link.use_sites(ids, self.models).inputs():
            raise AssertionError("incorrect model site reuse")
        if image.images is not None:
            image.publish(self.sites.cached())
        by_file = files.by_file if isinstance(files, Scopes) else {file_id(s): s for s in files}
        inputs = self.sites.inputs()
        selected = {by_file[i].path: digest for i, digest in inputs}
        super().__init__(reader, [by_file[i] for i, _ in inputs])
        self.questions = PerFileRead(reader.tracer, "django.use-sites", selected, str, "")
        self.values: list[tuple[int, str]] = []
        self.failed: dict[int, str] = {}
        self.shapes: dict[int, str] = {}
        self.errors: dict[int, str] = {}

    def prepare(self, keys: Sequence[str]) -> None:
        if keys:
            fresh = self.link.django_uses([file_id(self.files[k]) for k in keys], self.models, VOCABULARY)
            self.shapes = self.link.use_values(fresh)
            self.errors = dict(fresh.failed())

    def file_item(self, scope: FileScope) -> ItemOutput:
        self.questions.read(scope.path)
        i = file_id(scope)
        return ItemOutput([], [self.errors.get(i), self.shapes.get(i)])

    def take(self, key: str, data: Any) -> None:
        i = file_id(self.files[key])
        error, shape = data
        if error is not None:
            self.failed[i] = error
        else:
            self.values.append((i, shape))

    @staticmethod
    def failure_edge(scope: FileScope, text: str) -> Edge:
        """A file the link could not read: `text` is the failure text the link gave it."""
        return failure_text_edge("reference", USES_PRODUCER, scope.site(-1, 0, 0), scope.base_contexts, text)

    @staticmethod
    def aggregate_edges(scope: FileScope, found: list[AttributeUse]) -> list[Edge]:
        """`import a.b` then `a.b.Model`: L1 only counts these, so the shape stays unknown."""
        out: list[Edge] = []
        for use in found:
            hit = use.found.hit
            if hit is None:
                continue
            out.append(
                Edge(
                    kind="reference",
                    site=scope.site(use.scope, use.line, use.column),
                    surface=use.found.surface,
                    targets=(hit.origin,),
                    resolution=Resolution.RESOLVED,
                    contexts=scope.contexts(0, use.scope),
                    producer=USES_PRODUCER,
                    via=hit.via,
                    use="aggregate",
                    attrs=(("count", str(use.count)),),
                )
            )
        return out

    def finish(self) -> list[Edge | StagedRefinements]:
        files = self.all_files
        aggregates = self.aggregates
        failed = self.failed
        staged = self.link.stage_uses(self.sites, self.values)
        out: list[Edge | StagedRefinements] = []
        if isinstance(files, Scopes):
            paths = set(aggregates) | {files.by_file[i].path for i in failed if i in files.by_file}
            files = files.select(paths, paths=True)
        for scope in files:
            text = failed.get(file_id(scope))
            if text is not None:
                out.append(self.failure_edge(scope, text))
                continue
            out.extend(self.aggregate_edges(scope, aggregates.get(scope.path, [])))
        if len(staged):
            out.append(StagedRefinements(staged))
        return out
