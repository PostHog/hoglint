"""An engine over a test's graph, its run's inputs captured from a directory read as it is."""

from __future__ import annotations

from pathlib import Path

from hoglint.config.model import Config
from hoglint.index import GraphIndex
from hoglint.model import Graph
from hoglint.plugins import DirectoryFiles
from hoglint.rule_inputs import RuleInputs
from hoglint.rules.engine import Engine


def rule_inputs(config: Config, root: Path | None) -> RuleInputs:
    """What a run of `config` over the directory `root` reads."""
    files = DirectoryFiles(root) if root is not None else None
    return RuleInputs.capture(config, files)


def engine_of(
    config: Config,
    graph: Graph,
    root: Path | None,
    index: GraphIndex | None = None,
) -> Engine:
    return Engine(config, graph, rule_inputs(config, root), index)
