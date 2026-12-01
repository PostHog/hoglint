"""The closure and the group graph of `hoglint watched` (hoglint/closure.py), on hand-made snapshots.
The model repository's cases are in tests/model_repo/test_watched.py."""

from __future__ import annotations

import pytest

from hoglint.closure import ImportClosure, SnapshotPaths
from hoglint.ledger.listing import LINK_MODE, Links

FILE = "100644"


def snapshot(files: list[str], links: dict[str, str] | None = None) -> SnapshotPaths:
    links = links or {}
    modes = dict.fromkeys(files, FILE) | dict.fromkeys(links, LINK_MODE)
    directories = {path.rsplit("/", 1)[0] for path in modes if "/" in path}
    for directory in list(directories):
        while "/" in directory:
            directory = directory.rsplit("/", 1)[0]
            directories.add(directory)
    return SnapshotPaths(Links(modes, links), frozenset(directories))


def group_of(path: str) -> str | None:
    """The product directory, as the zones' `within = "products/{product}"` would give it."""
    parts = path.split("/")
    return parts[1] if parts[0] == "products" and len(parts) > 2 else None


@pytest.mark.parametrize(
    ("path", "links", "linked"),
    [
        ("p/a.md", {}, []),
        # A link chain: each hop by text, then the file it ends at.
        ("p/CLAUDE.md", {"p/CLAUDE.md": "hop.md", "p/hop.md": "../q/AGENTS.md"}, ["p/hop.md", "q/AGENTS.md"]),
        # A chain that dangles still names its deleted last hop.
        ("p/x.md", {"p/x.md": "gone.md"}, ["p/gone.md"]),
        # A hop through a linked directory also names the file's real location.
        ("p/y.md", {"p/y.md": "../d/a.md", "d": "p"}, ["d/a.md", "p/a.md"]),
        # A path under a linked directory runs through its real location.
        ("d/a.md", {"d": "p"}, ["p/a.md"]),
        # A link that leaves the snapshot names nothing outside it.
        ("p/out.md", {"p/out.md": "../../elsewhere.md"}, []),
    ],
)
def test_a_path_runs_through_each_hop_and_where_it_ends(path: str, links: dict[str, str], linked: list[str]) -> None:
    paths = snapshot(["p/a.md", "q/AGENTS.md"], links)
    assert sorted(paths.linked(path)) == linked


def test_a_link_loop_ends_nowhere() -> None:
    paths = snapshot([], {"p/a": "b", "p/b": "a"})
    assert paths.real("p/a") is None
    assert set(paths.linked("p/a")) == {"p/b"}


FILES = [
    "products/alpha/__init__.py",
    "products/alpha/backend/__init__.py",
    "products/alpha/backend/facade/api.py",
    "products/alpha/backend/logic/__init__.py",
    "products/alpha/backend/logic/rules.py",
    "products/alpha/backend/logic/deep.py",
    "products/alpha/backend/helpers.py",
    "products/alpha/backend/cold.py",
    "products/beta/__init__.py",
    "products/beta/backend/__init__.py",
    "products/beta/backend/use_alpha.py",
    "products/gamma/__init__.py",
    "products/gamma/backend/__init__.py",
    "products/gamma/backend/alone.py",
    "posthog/__init__.py",
    "posthog/wrapper.py",
    "posthog/models.py",
]
IMPORTS = [
    ("products/alpha/backend/facade/api.py", "products/alpha/backend/logic/rules.py"),
    ("products/alpha/backend/logic/rules.py", "products/alpha/backend/logic/deep.py"),
    ("products/beta/backend/use_alpha.py", "products/alpha/backend/helpers.py"),
    ("products/beta/backend/use_alpha.py", "posthog/models.py"),
    ("posthog/wrapper.py", "posthog/models.py"),
    ("posthog/models.py", "products/gamma/backend/alone.py"),
]


def closure_of(groups: tuple[str, ...] = ("alpha", "beta", "gamma")) -> ImportClosure:
    return ImportClosure(IMPORTS, group_of, groups, snapshot(FILES))


def test_the_closure_adds_what_runs_inside_the_group_and_what_others_import() -> None:
    closed = closure_of().closure("alpha", ["products/alpha/backend/facade/api.py"])
    assert closed == [
        "products/alpha/__init__.py",
        "products/alpha/backend/__init__.py",
        "products/alpha/backend/facade/api.py",
        "products/alpha/backend/helpers.py",  # beta imports it
        "products/alpha/backend/logic/__init__.py",
        "products/alpha/backend/logic/deep.py",  # through rules.py
        "products/alpha/backend/logic/rules.py",
    ]


def test_a_core_file_in_a_watched_set_brings_no_core_import() -> None:
    """Core's imports are core's: a change there runs every suite anyway."""
    closed = closure_of().closure("beta", ["posthog/wrapper.py"])
    assert closed == ["posthog/wrapper.py"]


def test_core_routes_no_edge_and_a_group_with_no_import_is_no_node() -> None:
    graph = closure_of().graph()
    # beta -> core -> gamma is no edge; gamma is a node, as core imports it.
    assert graph == {"alpha": [], "beta": ["alpha"], "gamma": []}
    assert "delta" not in ImportClosure(IMPORTS, group_of, ["alpha", "beta", "delta"], snapshot(FILES)).graph()


def test_a_group_outside_the_level_is_no_node() -> None:
    assert closure_of(("beta", "gamma")).graph() == {"beta": [], "gamma": []}
