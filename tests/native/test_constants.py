"""The numbers Python reads from the binding (`hoglint.constants`): each has its one
source in Rust, so these tests check only that the binding hands out what Python needs."""

from __future__ import annotations

from hoglint.constants import callee_fields, context_bits, context_order, context_sets, statement_flags
from hoglint.model import Context

from native.require import native_module


def test_every_statement_flag_is_its_own_bit() -> None:
    native_module()
    flags = statement_flags()
    assert set(flags) == {"TYPE_ONLY", "TC_ELSE", "FUNC", "CLASS", "TRY", "IF", "BLOCK"}
    assert sorted(flags.values()) == [1 << bit for bit in range(len(flags))]


def test_the_link_names_every_context_once() -> None:
    native_module()
    assert sorted(context_order()) == sorted(Context)
    assert context_bits([Context.PROD, "test"]) == 0b11
    assert context_sets()[context_bits([Context.TYPE_ONLY, Context.CONDITIONAL])] == {
        Context.TYPE_ONLY,
        Context.CONDITIONAL,
    }


def test_each_call_kind_names_where_its_callee_sits() -> None:
    native_module()
    assert set(callee_fields()) == {"calls", "callees"}
