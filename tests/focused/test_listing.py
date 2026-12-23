"""The listings a focused check builds from the staged tree on every check (`staged_sources`,
`rolled_listing`), against a real git tree with a link, a file the index lacks and a path only
the index holds."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from hoglint.focused.index import NULL_OID, REGULAR_MODE, rolled_listing, staged_sources
from hoglint.ledger.listing import LINK_MODE, TreeListing

CHANGED = "1" * 40
INDEX_ONLY = "2" * 40


def staged_tree(root: Path) -> TreeListing:
    """A tree whose paths sort differently by name and by byte: `a-c.txt`, `a.py`, `a/b.py`."""
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "a").mkdir()
    (root / "a.py").write_text("A = 1\n")
    (root / "a/b.py").write_text("B = 1\n")
    (root / "a-c.txt").write_text("notes\n")
    (root / "gone.py").write_text("GONE = 1\n")
    os.symlink("a.py", root / "link.py")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    tree = subprocess.check_output(["git", "-C", str(root), "write-tree"], text=True).strip()
    return TreeListing.ls_tree(root, tree)


def test_staged_sources_follow_links_to_their_target_blob(tmp_path: Path) -> None:
    staged = staged_tree(tmp_path)
    sources = staged_sources(staged)
    assert sorted(sources) == ["a.py", "a/b.py", "gone.py", "link.py"]
    assert sources["link.py"] == sources["a.py"] == staged.blobs["a.py"]
    assert NULL_OID not in sources.values()


def test_rolled_listing_keeps_git_order_links_and_the_index_blobs(tmp_path: Path) -> None:
    staged = staged_tree(tmp_path)
    same = staged.blobs["a.py"]
    rolled = {"a.py": same, "a/b.py": CHANGED, "link.py": same}

    listing = rolled_listing(staged, rolled, staged_sources(staged))
    assert list(listing.modes) == ["a-c.txt", "a.py", "a/b.py", "link.py"]
    assert listing.modes["link.py"] == LINK_MODE
    assert listing.link_oids["link.py"] == staged.link_oids["link.py"]
    assert (listing.modes["a/b.py"], listing.blobs["a/b.py"]) == (REGULAR_MODE, CHANGED)

    with_index_only = rolled_listing(staged, {**rolled, "a/0.py": INDEX_ONLY}, staged_sources(staged))
    assert list(with_index_only.modes) == ["a-c.txt", "a.py", "a/0.py", "a/b.py", "link.py"]
    assert with_index_only.blobs["a/0.py"] == INDEX_ONLY
