"""Class escapes and rebinding imports seen by watched registration lists."""

from __future__ import annotations

import pytest

from model_repo.shapes_round7_cases import case
from model_repo.test_watched_shapes import answer_of


@pytest.mark.parametrize(
    ("name", "body", "passes"),
    [
        (
            "nested_holder",
            "class Outer:\n    class Inner:\n        flows = WORKFLOWS\n"
            "def change(cls):\n    cls.Inner.flows.append(BFlow)\nchange(Outer)\n",
            False,
        ),
        (
            "duplicate_holder",
            "class Holder:\n    flows = WORKFLOWS\n"
            "def change(cls):\n    cls.flows.append(BFlow)\nchange(Holder)\nchange(Holder)\n",
            False,
        ),
        (
            "prefix_boundary",
            "class HolderExtra:\n    flows = WORKFLOWS\nclass Holder:\n    value = 1\n"
            "def consume(cls):\n    print(cls)\nconsume(Holder)\n",
            True,
        ),
    ],
)
def test_sequence_touches(tmp_path_factory: pytest.TempPathFactory, name: str, body: str, passes: bool) -> None:
    shape = case(name, body, "watched" if passes else "unread", name)
    answer = answer_of(tmp_path_factory, {name: shape})
    group = answer["groups"][name]
    assert group["passes"] is passes, group["reasons"]
    if passes:
        assert f"products/{name}/backend/temporal/a.py" in group["watched"]
    else:
        assert any(shape["reason"] in reason for reason in group["reasons"])


@pytest.mark.parametrize(
    ("name", "body", "watched"),
    [
        ("direct_rebind", "from .replacement import WORKFLOWS\n", "b"),
        ("alias_rebind", "from .replacement import OTHER as WORKFLOWS\n", "b"),
        ("other_name", "from .replacement import WORKFLOWS as OTHER\n", "a"),
        ("star_rebind", "from .replacement import *\n", None),
        ("self_import", "import products.{p}.backend.facade.temporal as current\n", None),
        ("self_from", "from products.{p}.backend.facade import temporal as current\n", None),
    ],
)
def test_import_rebinds(tmp_path_factory: pytest.TempPathFactory, name: str, body: str, watched: str | None) -> None:
    replacement = "from products.{p}.backend.temporal.b import BFlow\nWORKFLOWS = [BFlow]\nOTHER = [BFlow]\n"
    shape = case(
        name, body, "watched" if watched else "unread", name, files={"backend/facade/replacement.py": replacement}
    )
    group = answer_of(tmp_path_factory, {name: shape})["groups"][name]
    assert group["passes"] is (watched is not None), group["reasons"]
    if watched:
        assert f"products/{name}/backend/temporal/{watched}.py" in group["watched"]
    else:
        assert any(shape["reason"] in reason for reason in group["reasons"])
