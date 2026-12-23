"""Limit 9 in the body of `if __name__ == "__main__":` (CASES.md `MB`). Importing the file does not
run that block, so a module value it hands on is a limit site, as in a function body, and unreads
no module.

`PASSES` share one run. A case of `FAILS` may change any module, so each runs alone."""

from __future__ import annotations

from typing import Any

import pytest

from model_repo.shapes_round9b_cases import row
from model_repo.test_watched_shapes import answer_of

MAIN = 'if __name__ == "__main__":\n'
HANDOFF = 'any(getattr(m, "__file__", None) == "x" for m in list(sys.modules.values()))'

PASSES = {
    "mg_guarded": f"import sys\n\n{MAIN}    print({HANDOFF})\n",
    "mg_elif_reversed": (
        f'import sys\n\nif len(sys.argv) > 9:\n    pass\nelif "__main__" == __name__:\n    print({HANDOFF})\n'
    ),
    "mg_class_and_default": (
        f"import sys\n\n{MAIN}    class Found:\n        any = {HANDOFF}\n\n"
        f"    def found(x={HANDOFF}):\n        return x\n"
    ),
    # The script hands its own module on, as `pytest.main(plugins=[...])` takes it.
    "mg_own_module": f"import sys\n\n{MAIN}    print([sys.modules[__name__]], {HANDOFF})\n",
    "mg_sys": f"import sys\n\n{MAIN}    print(dir(sys))\n",
    "mg_proved_module": f'import importlib\n\n{MAIN}    print(importlib.import_module("json"))\n',
}
FAILS = {
    "mg_else": f"import sys\n\n{MAIN}    pass\nelse:\n    print({HANDOFF})\n",
    "mg_not_equal": f'import sys\n\nif __name__ != "__main__":\n    print({HANDOFF})\n',
    "mg_rebound": f'import sys\n\n__name__ = "__main__"\n{MAIN}    print({HANDOFF})\n',
    "mg_rebound_in_globals": f'import sys\n\nglobals()["__name__"] = "__main__"\n{MAIN}    print({HANDOFF})\n',
    "mg_rebound_on_its_module": (
        f'import sys\n\nsys.modules[__name__].__name__ = "__main__"\n{MAIN}    print({HANDOFF})\n'
    ),
    "mg_parameter": (
        f"import sys\n\n\ndef run(__name__):\n    class Found:\n        {MAIN}            print({HANDOFF})\n\n\n"
        'run("__main__")\n'
    ),
    "mg_change": f'import sys\n\n{MAIN}    _n = "a" + "b"\n    sys.modules[_n].WORKFLOWS = []\n',
    "mg_import_machinery": f"import importlib.machinery\n\n{MAIN}    print(importlib.machinery.SOURCE_SUFFIXES)\n",
}


def answer(tmp_path_factory: pytest.TempPathFactory, shapes: dict[str, str]) -> dict[str, Any]:
    return answer_of(tmp_path_factory, {p: row(p, g, "", "main guard") for p, g in shapes.items()})


@pytest.fixture(scope="module")
def passing(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return answer(tmp_path_factory, PASSES)


@pytest.mark.parametrize("p", PASSES)
def test_a_handoff_in_the_main_block_unreads_no_module(passing: dict[str, Any], p: str) -> None:
    group = passing["groups"].get(p, {"passes": True, "reasons": []})
    assert group["passes"], group["reasons"]


def test_each_handoff_in_the_main_block_is_a_limit_site(passing: dict[str, Any]) -> None:
    sites = [site for site in passing["limits"] if site["site"].startswith("products/mg_")]
    assert {(site["limit"], site["def"]) for site in sites} == {("limit-9", ""), ("limit-9", "Found")}
    # `mg_proved_module` has none: a literal names the module.
    assert [site["site"].split("/")[1] for site in sites] == [
        "mg_class_and_default",
        "mg_class_and_default",
        "mg_elif_reversed",
        "mg_guarded",
        "mg_own_module",
        "mg_sys",
    ]
    assert all('in an `if __name__ == "__main__":` block' in site["what"] for site in sites)


@pytest.mark.parametrize("p", FAILS)
def test_other_code_that_may_change_any_module_still_fails(tmp_path_factory: pytest.TempPathFactory, p: str) -> None:
    group = answer(tmp_path_factory, {p: FAILS[p]})["groups"][p]
    assert not group["passes"]
