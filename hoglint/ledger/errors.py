"""Errors that end a run with a one-line reason, not a traceback."""

from __future__ import annotations


class EngineError(Exception):
    """hoglint cannot run: its native module or extractor is missing or stale, the engine failed,
    or git cannot give an input the run reads. The command exits 3. `compare` reports a base
    engine that cannot run with its full output, as a change it did not judge (exit 3 too)."""


class ConfigError(Exception):
    """One or more problems in the policy files. hoglint runs no rule while any exists. It lives
    here so code the config package imports can raise it too."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("\n".join(problems))


class RepoRootError(Exception):
    """The repo root is not the top of a git working tree. The CLI reports it as a config error;
    it lives here because the ledger cannot import the config package."""

    def __init__(self, problem: str) -> None:
        self.problems = [problem]
        super().__init__(problem)
