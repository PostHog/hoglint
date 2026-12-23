from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import orjson
from hoglint.core.config import CoreConfig
from hoglint.core.postings import Scopes
from hoglint.native.analysis import LITE_KINDS
from hoglint.native.build import NativeStore
from hoglint.native.config import link_config
from hoglint.native.snapshot import BlobSnapshot

from native.require import native_module

SOURCES = {
    "app/__init__.py": "",
    "app/base.py": "class Base:\n    pass\n",
    "app/models.py": "from app.base import Base\n\nclass Child(Base):\n    pass\n\nclass Grandchild(Child):\n    pass\n\nclass Other:\n    pass\n",
    "app/wiring.py": "from app import signals\n\nsignals.saved.connect(handler)\nsignals.saved.disconnect(handler)\n",
    "app/use.py": "import app.models\nimport json\n\napp.models.Child.objects.all()\njson.Child.x\n",
}


def linked(root: Path) -> Any:
    native = native_module()
    repo = root / "repo"
    for path, text in SOURCES.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    snapshot = BlobSnapshot.index(repo)
    paths = sorted(snapshot.blobs)
    blobs = [(path, *snapshot.blobs[path]) for path in paths]
    extract = {
        "first_party": ["app"],
        "kinds": [],
        "watch_callees": ["connect", "disconnect"],
        "lite_kinds": list(LITE_KINDS),
    }
    config = link_config(CoreConfig(), tuple(paths), {})
    link, _ = native.link_blobs(str(repo), blobs, [], json.dumps(extract), json.dumps(config), None, 1)
    return link


def test_pack_queries_answer_from_the_link(tmp_path: Path) -> None:
    link = linked(tmp_path)
    assert link.subclasses("app.base.Base") == [
        ("app.base", "Base"),
        ("app.models", "Child"),
        ("app.models", "Grandchild"),
    ]
    rows = [(link.paths()[file], orjson.loads(row)[5]) for file, row in link.rows_named("calls", ["connect"])]
    assert rows == [("app/wiring.py", "signals.saved.connect")]
    imports = link.import_rows_named(["Base", "signals"])
    assert [link.paths()[file] for file, _ in imports] == ["app/models.py", "app/wiring.py"]
    assert imports == [
        (file, tuple(row))
        for file in range(len(link.paths()))
        for row in orjson.loads(link.raw(file, "imports") or b"[]")
        if row[6] in ("Base", "signals")
    ]
    wiring = link.paths().index("app/wiring.py")
    assert link.mentions(wiring, ["callees"], link.words(["saved.connect"], [])) is True
    assert link.mentions(wiring, ["uses"], link.words([], [".disconnect"])) is True
    assert link.mentions(wiring, ["imports", "callees"], link.words(["Base"], [".delete"])) is False
    scopes = link.scope_files()
    uses = [
        (link.paths()[scopes[scope]], line, hit)
        for scope, _, line, _, _, (_, hit, _) in link.uses_to([("app.models", "Child")])
    ]
    assert uses == [("app/use.py", 4, ("class", [("app.models", "Child")]))]
    oids = dict(zip(link.paths(), link.blob_keys(), strict=True))
    assert oids == {path: oid for path, (oid, _) in BlobSnapshot.index(tmp_path / "repo").blobs.items()}
    store = NativeStore(link, link.paths())
    record = store.records["app/models.py"]
    decoded = (record["path"], record["status"], record["defs"])
    store.forget_decoded()
    assert sorted(dict.keys(record)) == ["path", "status"]
    assert (record["path"], record["status"], record["defs"]) == decoded
    calls = link.raw(wiring, "calls")
    assert link.release_facts() is True
    assert link.raw(wiring, "calls") == calls
    with pytest.raises(ValueError, match="released its fact rows"):
        link.resolve_name("app.models", "Child")


def test_ordered_postings_preserve_shadowing_and_row_positions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(
        SOURCES, "app/probe.py", "class Gone: pass\nGone = 2\na.connect()\nb.disconnect()\na.connect()\n"
    )
    link = linked(tmp_path)
    assert [link.paths()[i] for i in link.files_with_rows("calls")] == ["app/probe.py", "app/wiring.py"]
    assert link.files_with_rows("no-such-kind") == []
    assert link.subclasses("app.probe.Gone") == []
    rows = link.rows_named("calls", ["disconnect", "connect", "connect"])
    assert [orjson.loads(row)[5] for _, row in rows] == [
        "a.connect",
        "b.disconnect",
        "a.connect",
        "signals.saved.connect",
        "signals.saved.disconnect",
    ]
    assert link.rows_named("calls", ["missing"]) == []
    assert link.rows_named("calls", ["connect"]) == [rows[0], rows[2], rows[3]]


def grouped(scopes: Scopes) -> dict[str, list[Any]]:
    """Each module's scopes, as discovery selects them."""
    return {module: scopes.group(module) for module in scopes.last}


def test_root_selection_preserves_discovery_and_last_writer() -> None:
    names = ["pkg.x", "pkg2", "pkg", "pkg.y", "pkg.x", "pkg-other", "pkg.deep.inner"]
    rows: list[Any] = [
        SimpleNamespace(path=str(i), module=name, base_contexts=set(), record=SimpleNamespace(file=i))
        for i, name in enumerate(names)
    ]
    scopes = Scopes(rows)
    for roots, ids in [
        (("pkg", "pkg.deep"), [0, 2, 3, 4, 6]),
        (("pkg.x",), [0, 4]),
        (("pkg2", "pkg", "pkg-other"), list(range(7))),
        ((), []),
    ]:
        found = scopes.subset(roots)
        assert found.ids == ids
        assert list(found.paths) == [str(i) for i in ids]
        assert list(found.last.values()) == list({names[i]: rows[i] for i in ids}.values())
        assert found.select(grouped(found)) == [rows[i] for i in ids]
    for removed in ([0], [4], [0, 4], [2, 3, 6]):
        reduced = scopes.without([rows[i] for i in removed])
        rebuilt = Scopes(s for i, s in enumerate(rows) if i not in removed)
        assert list(reduced.last.items()) == list(rebuilt.last.items())
        assert grouped(reduced) == grouped(rebuilt)
        assert reduced.ids == rebuilt.ids
        assert reduced.names == rebuilt.names
        assert sorted(reduced.order, key=reduced.order.__getitem__) == list(rebuilt.order)
    assert scopes.ids == list(range(7))
