"""A project's Python whose site-packages is a test directory, for tests that read third-party
sources without installing them."""

from __future__ import annotations

import dataclasses
from pathlib import Path

from hoglint.project_python import ProjectLookup, ProjectPython


def stub_site_lookup(site: Path, builtins: tuple[str, ...] | None = None) -> ProjectLookup:
    """A lookup that has found the running interpreter, with `site` as its site-packages, and
    `builtins` as its builtin names when given."""
    project = ProjectPython.of_running()
    project.answer = dataclasses.replace(project.answer, purelib=site)
    if builtins is not None:
        project.answer = dataclasses.replace(project.answer, builtins=builtins)
    lookup = ProjectLookup(site)
    lookup.found = project
    return lookup
