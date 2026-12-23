"""The PostHog pack: the repo's own producer (drives), for the `[posthog]` section. Core derives
the signature slots of contract surfaces itself (`src/link/surface.rs`)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from hoglint.core.harness import ProducerPlan, ProducerStep
from hoglint.facts import FactNeeds
from hoglint.packs.posthog.drives import DRIVES_PRODUCER, DriveItems, DrivesProducer
from hoglint.plugins import PackReader, PackServices, PackSink

SECTION = "posthog"
EDGE_KINDS = frozenset({"drives"})
FACT_NEEDS = FactNeeds(
    kinds=frozenset(
        {"imports", "defs", "assigns", "refs", "uses", "calls", "callees", "names", "tags", "watched", "branches"}
    ),
    watch_callees=frozenset({"patch", "object"}),
    watch_keys=frozenset({"kind"}),
)


class PosthogPack:
    name = SECTION
    allowed_keys: frozenset[str] = frozenset()
    edge_kinds = EDGE_KINDS
    refined_kinds: frozenset[str] = frozenset()

    def fact_needs(self, section: Mapping[str, Any]) -> FactNeeds:
        return FACT_NEEDS

    def produce(self, section: Mapping[str, Any], reader: PackReader, sink: PackSink, services: PackServices) -> None:
        self.run(reader, sink)

    @staticmethod
    def run(reader: PackReader, sink: PackSink) -> None:
        def items() -> DriveItems:
            return DriveItems(DrivesProducer(reader))

        step = ProducerStep(DRIVES_PRODUCER, EDGE_KINDS, items=items)
        ProducerPlan([step], SECTION).run(sink, reader)


POSTHOG_PACK = PosthogPack()
