"""Puts tests/ on sys.path, so test files share fixtures through `core.support`, and frees what a test
process would keep and a command would not."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from hoglint.ledger.envelope import ConfigInputs


@pytest.fixture(autouse=True)
def no_config_outlives_its_test() -> Iterator[None]:
    """`ConfigInputs.taken` keeps every config the process loads. A command loads a few and exits. A
    test session loads thousands, and each full collection in the code under test then walks them
    all."""
    yield
    ConfigInputs.taken.clear()
