"""`django.uses`: the link judges every use and refines its edge (D49), with no Python object per
use. The aggregate edges and the failure edges stay here: there are few.

Core makes one `reference` edge per use site, with its use position. The link reads those whose
target is a model, refines each with its Django shape, and follows locals the use flows into
(`qs = M.objects.filter(); qs.update()`), which only the derived rows of those files show. The
core edge stays the one edge of the use. A file the link cannot read fails whole, and the link
words that failure (D169).
"""

from __future__ import annotations

from typing import Any

from hoglint.core.harness import failure_text_edge
from hoglint.core.sites import FileScope
from hoglint.model import Edge, Resolution
from hoglint.native.graph import NativeSink
from hoglint.packs.django.models import ModelRegistry
from hoglint.packs.django.shapes import VOCABULARY
from hoglint.packs.django.uses import USES_PRODUCER
from hoglint.plugins import AttributeUse, PackReader


def file_id(scope: FileScope) -> int:
    record: Any = scope.record
    return record.file


class NativeUses:
    """Runs `django.uses` in the link, into a native sink."""

    def __init__(self, reader: PackReader, registry: ModelRegistry, sink: NativeSink) -> None:
        self.reader = reader
        self.registry = registry
        self.sink = sink

    @staticmethod
    def failure(scope: FileScope, text: str) -> Edge:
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

    def produce(self, files: list[FileScope], kinds: frozenset[str]) -> list[Edge]:
        """The producer's edges by file: a failure edge for a file the link could not read, else
        its aggregate edges. Its refinements go into the sink last, once nothing else can fail."""
        models = self.registry.models
        aggregates = {scope.path: found for scope, found in self.reader.uses_to(files, models)}
        link = self.sink.graph.link
        staged = link.django_uses(
            [file_id(scope) for scope in files], [(m.module, m.symbol) for m in models], VOCABULARY
        )
        failed = dict(staged.failed())
        out: list[Edge] = []
        for scope in files:
            text = failed.get(file_id(scope))
            if text is not None:
                out.append(self.failure(scope, text))
                continue
            out.extend(self.aggregate_edges(scope, aggregates.get(scope.path, [])))
        if len(staged):
            self.sink.refine_staged(USES_PRODUCER, kinds, staged)
        return out
