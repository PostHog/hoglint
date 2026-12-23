"""What one run reads besides its sources' facts, captured once by the shell before the core runs.

`Runner.run` builds one `RunInputs` per run: the policy as loaded and as the core reads it (its
data files anchored), the ledger, the exceptions file, the bytes of the packs' policy files, and what the rules read besides the graph (`RuleInputs`: the day, the
providers, the coverage inputs and the missing external packages). The graph build and the rule
engine take their inputs from it instead of reading them again. `RunLoads` loads a policy root's
config and exceptions, and lists a git tree, once per command, for every reader of the same root
or tree.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from hoglint.config import CONFIG_FILE, Config, load_config
from hoglint.ledger import parsed
from hoglint.ledger.file import LedgerFile
from hoglint.ledger.inputs import RunPatterns
from hoglint.ledger.listing import Listings
from hoglint.rule_inputs import RuleInputs
from hoglint.rules.exceptions import ExceptionsFile
from hoglint.source import PackPolicies


def parse_exceptions(text: str, config: Config, name: str) -> ExceptionsFile:
    try:
        data = parsed.table(text)
    except tomllib.TOMLDecodeError as error:
        return ExceptionsFile(problems=[f"{name}: {error}"])
    return ExceptionsFile.parse(data, config, name)


def read_exceptions(path: Path, config: Config) -> ExceptionsFile:
    """The exceptions file at `path`, or no entries when there is none."""
    if not path.is_file():
        return ExceptionsFile()
    return parse_exceptions(path.read_text(), config, path.name)


class RunLoads:
    """Each policy root's config and exceptions file, loaded once, and each git tree's listing
    (`Listings`). A policy root is a scratch directory written for one tree, or the repo itself,
    so its files do not change while the command runs. `historical` loads a base commit's config
    (`load_config`); it is part of the key. A config that does not load raises each time it is
    asked for."""

    def __init__(self) -> None:
        self.listings = Listings()
        self.configs: dict[tuple[Path, bool], Config] = {}
        self.exception_files: dict[tuple[Path, bool], ExceptionsFile] = {}
        # By config object, each kept with its config so no other object takes its id.
        self.patterns_of: dict[int, tuple[Config, RunPatterns]] = {}

    def config(self, root: Path, historical: bool = False) -> Config:
        key = (root, historical)
        found = self.configs.get(key)
        if found is None:
            found = self.configs[key] = load_config(root, root / CONFIG_FILE, historical=historical)
        return found

    def patterns(self, config: Config) -> RunPatterns:
        """The path patterns of everything a run of `config` reads (`RunPatterns`), one per config."""
        found = self.patterns_of.get(id(config))
        if found is None:
            found = self.patterns_of[id(config)] = (config, RunPatterns(config))
        return found[1]

    def exceptions(self, root: Path, historical: bool = False) -> ExceptionsFile:
        """The exceptions file the policy at `root` names, read under its config."""
        key = (root, historical)
        found = self.exception_files.get(key)
        if found is None:
            config = self.config(root, historical)
            found = self.exception_files[key] = read_exceptions(root / config.ledger.exceptions, config)
        return found


@dataclass(frozen=True, slots=True)
class RunInputs:
    """`config` is the policy as loaded, which the run's key reads; `judged` is the same policy
    with its data files anchored (`PolicyFiles.anchored`), which packs and rules read. The code
    comes from `code_root`."""

    code_root: Path
    config: Config
    judged: Config
    ledger: LedgerFile
    exceptions: ExceptionsFile
    packs: PackPolicies
    rules: RuleInputs
