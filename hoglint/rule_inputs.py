"""What the rules read besides the graph and the policy, captured before they run.

The shell opens the providers and the coverage inputs, reads the classification files, and asks
which `[discovery] external` packages this interpreter lacks, once per run (`RuleInputs.capture`).
The rules use these opened providers during judgment.
Provider code can still consult the installed environment. A coverage adapter that fails
to open leaves its error here for every reader.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from hoglint.config.model import Config
from hoglint.config.schema import as_tuple
from hoglint.labels import ProviderRunner
from hoglint.plugins import REGISTRY, RunFiles, open_coverage
from hoglint.project_python import ProjectPython
from hoglint.rules.rule_store import RuleImages


def coverage_key(name: str, options: Mapping[str, Any]) -> str:
    """One coverage input by its adapter and options, the same for every rule and level that
    names them."""
    return json.dumps([name, options], sort_keys=True, default=str)


@dataclass(frozen=True, slots=True)
class OpenedCoverage:
    """A coverage adapter's handle for the run, or the words of the error that opening it raised."""

    handle: Any = None
    error: str = ""


def missing_externals(config: Config) -> tuple[tuple[str, str], ...]:
    """An item per `[discovery] external` package with no directory in the site-packages of the
    project's Python, the only place the run reads third-party sources from (`site_packages_files`)."""
    project = ProjectPython.current()
    site = project.purelib
    out = []
    for package in as_tuple(config.discovery.get("external")):
        if not (site / package).is_dir():
            reason = (
                f"[discovery] external names {package}, but {project.describe()} has no {package} "
                "package installed, so the run reads none of its sources; install it there, or name the "
                "interpreter that has it in [discovery] python"
            )
            out.append((package, reason))
    return tuple(out)


@dataclass(frozen=True, slots=True)
class RuleInputs:
    """`files` are the run's snapshot (`RunFiles`); None when the run has no files to read, and
    the rules that need them say so. `classifications` holds the bytes of each classification
    file a rule names, None for one the snapshot lacks."""

    files: RunFiles | None
    providers: ProviderRunner
    missing_externals: tuple[tuple[str, str], ...] = ()
    coverage: Mapping[str, OpenedCoverage] = field(default_factory=dict)
    classifications: Mapping[str, bytes | None] = field(default_factory=dict)

    images: RuleImages | None = field(default=None, compare=False, repr=False)

    # Verified link parent and the writer paths replaced in that link.
    delta: tuple[str, str, list[str], list[str]] | None = None

    @staticmethod
    def capture(config: Config, files: RunFiles | None, scoped: bool = False) -> RuleInputs:
        """The inputs a run of `config` over `files` reads. A `scoped` run (the quick check's)
        serves no coverage or inventory rule and runs no level, so it opens no coverage input and
        reads no classification file."""
        if scoped:
            coverage: dict[str, OpenedCoverage] = {}
            classifications: dict[str, bytes | None] = {}
        else:
            coverage = RuleInputs.open_coverage(config, files)
            classifications = RuleInputs.read_classifications(config, files)
        return RuleInputs(
            files,
            ProviderRunner(config.providers.values(), files),
            missing_externals(config),
            coverage,
            classifications,
        )

    @staticmethod
    def read_classifications(config: Config, files: RunFiles | None) -> dict[str, bytes | None]:
        """The bytes of each rule's `classify` file, read from the run's snapshot as every other
        input is; None for a file the snapshot does not hold."""
        if files is None:
            return {}
        out: dict[str, bytes | None] = {}
        for spec in config.rules.values():
            if spec.classify and spec.classify not in out:
                found = files.file(spec.classify)
                out[spec.classify] = found.read_bytes() if found is not None else None
        return out

    @staticmethod
    def open_coverage(config: Config, files: RunFiles | None) -> dict[str, OpenedCoverage]:
        """Each coverage input a coverage rule or a level's `claimed_by` names, opened once."""
        if files is None:
            return {}
        named = [spec.inputs for spec in config.rules.values() if spec.primitive == "coverage" and spec.inputs]
        named += [level.claimed_by for level in config.levels.values() if level.claimed_by]
        out: dict[str, OpenedCoverage] = {}
        for pairs in named:
            name = str(dict(pairs).get("adapter"))
            options = {key: value for key, value in pairs if key != "adapter"}
            key = coverage_key(name, options)
            adapter = REGISTRY.coverage_adapters.get(name)
            # An adapter no plugin registers fails where its reader looks it up.
            if key in out or adapter is None:
                continue
            try:
                out[key] = OpenedCoverage(open_coverage(adapter, options, files))
            except Exception as error:  # noqa: BLE001 - unreadable inputs make their readers incomplete, never clean
                out[key] = OpenedCoverage(error=files.logical(str(error)) or type(error).__name__)
        return out

    def coverage_of(self, name: str, options: Mapping[str, Any]) -> OpenedCoverage:
        return self.coverage[coverage_key(name, options)]
