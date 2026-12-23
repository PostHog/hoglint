"""What Python keeps of labels: the providers it runs, and the words of a value.

Every label answer comes from Rust (src/link/rules/labels.rs, D168): what assignments, zones,
kinds, providers and registries set, which source set it, and each label set two ways. Python
runs the providers (`ProviderRunner`) and hands their values over, and words what comes back
(`label_text`, `render`).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from hoglint.config.model import ProviderSpec
from hoglint.model import Context
from hoglint.plugins import REGISTRY, Provided, RunFiles, importable, plugin_root
from hoglint.selectors import State, Value

HANDOUT_ZONES = "handout_zones"
# A type-only or test import hands nothing out (the export primitive's default exclude).
NOT_HANDED_CONTEXTS = frozenset({Context.TYPE_ONLY, Context.TEST})


def label_text(data: object) -> str:
    """A label value as text: as `str()` writes it, but a set with its items sorted. `str()` lists
    a set's items in hash order, which changes with the hash seed; a one-item set reads the same
    either way."""
    if not isinstance(data, frozenset):
        return str(data)
    if not data:
        return "frozenset()"
    return "frozenset({" + ", ".join(repr(item) for item in sorted(data)) + "})"


@dataclass(frozen=True, slots=True)
class Candidate:
    """What one source gives a field: a provider's value and the source that names it."""

    value: Any
    source: str
    override: bool


class ProviderRunner:
    """Fills provider-owned fields per path. A provider that fails is reported, never silent."""

    def __init__(self, specs: Iterable[ProviderSpec], files: RunFiles | None) -> None:
        self.specs = list(specs)
        self.files = files
        self.failures: dict[str, str] = {}
        self.handles: dict[str, Any] = {}
        for spec in self.specs:
            try:
                self.handles[spec.name] = self.open(spec)
            except Exception as error:  # noqa: BLE001 - a provider never crashes the run; its fields read as unknown
                text = f"{type(error).__name__}: {error}"
                self.failures[spec.name] = files.logical(text) if files is not None else text
        self.failed_fields = {name for spec in self.specs if spec.name in self.failures for name in spec.sets}

    def open(self, spec: ProviderSpec) -> Any:
        """In a run of a git tree the provider reads a root that holds only the files it declares."""
        if self.files is None:
            raise FileNotFoundError("no repo root to read provider files from")
        provider = REGISTRY.providers[spec.use]
        options = dict(spec.options)
        importable(provider)
        return provider.open(options, plugin_root(self.files, provider, options))

    def values(self, path: str) -> dict[str, Candidate]:
        out: dict[str, Candidate] = {}
        for spec in self.specs:
            if spec.name not in self.handles:
                continue
            source = f"provider {spec.name} ({spec.use})"
            produced = REGISTRY.providers[spec.use].values(self.handles[spec.name], path)
            for output, name in spec.bindings:
                if output not in produced:
                    continue
                value = produced[output]
                detail = ""
                if isinstance(value, Provided):
                    value, detail = value.value, value.detail
                out[name] = Candidate(value, f"{source}: {detail}" if detail else source, False)
        return out


def render(value: Value) -> str:
    """A value as `explain` shows it to a person."""
    if value.state is State.UNKNOWN:
        return "unknown"
    if value.state is State.NONE:
        return "none"
    if isinstance(value.data, frozenset):
        return ", ".join(sorted(value.data)) or "{}"
    if value.chain and len(value.chain) > 1:
        return f"{value.data}  (inside {', '.join(value.chain[1:])})"
    return str(value.data)
