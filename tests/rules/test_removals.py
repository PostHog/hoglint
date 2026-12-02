"""Removal records and clean packages (hoglint/ledger/removals.py) on scans built by hand: what each
ratchet blocks, and each bypass of 0.3.0's locks B and C that the Dec 1 attackers found, as a case
of its own."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from hoglint.ledger.growth import Renames
from hoglint.ledger.removals import RecordKey, RemovalCheck, RemovalRow, RemovalScan, record_line, records_of

SURFACE = "public-surface"
SECRET = "products.billing.logic.secret"
REFUND = "products.billing.logic.refund"


@dataclass(frozen=True)
class Use:
    """One row: `module` names `symbol` (written so), which resolves to `origin`."""

    module: str
    origin: str = SECRET
    symbol: str = ""
    kind: str = "import"
    allowed: bool = False
    unresolved: bool = False


def package_of(module: str) -> str:
    parts = module.split(".")
    return parts[1] if parts[0] == "products" else "core"


def scan(uses: list[Use], modules: list[str] | None = None, present: set[tuple[str, str]] | None = None) -> RemovalScan:
    """A scan with the rows of `uses`; every module a use names exists, and so do `modules`."""
    rows = []
    for at, use in enumerate(uses):
        symbol = use.symbol or use.origin
        rows.append(
            RemovalRow(
                rule=SURFACE,
                identity=(symbol, use.module, use.kind),
                source=use.module,
                package=package_of(use.module),
                origins=() if use.unresolved else (use.origin,),
                symbol=symbol,
                target=package_of(symbol),
                dst_module=symbol.rpartition(".")[0],
                allowed=use.allowed,
                path=use.module.replace(".", "/") + ".py",
                line=at + 1,
            )
        )
    packages: dict[str, list[str]] = {}
    for module in sorted({*(use.module for use in uses), *(modules or [])}):
        packages.setdefault(package_of(module), []).append(module)
    return RemovalScan((SURFACE,), rows, packages, frozenset(present or set()))


def check(
    before: RemovalScan,
    after: RemovalScan,
    base_records: set[RecordKey] | None = None,
    head_records: set[RecordKey] | None = None,
    renames: dict[str, str] | None = None,
) -> RemovalCheck:
    return RemovalCheck(before, after, Renames(renames or {}), base_records or set(), head_records or set())


def hits(found: RemovalCheck, kind: str) -> list[str]:
    return [hit.row.source for hit in found.result().hits if hit.kind == kind]


RECORD = (SURFACE, "alerts", SECRET)
ALERTS = ["products.alerts.use"]


def test_a_record_line_reads_back_and_a_0_3_0_record_is_no_record() -> None:
    assert records_of([record_line(RECORD)]) == {RECORD}
    assert records_of([("removed:public-surface", (SECRET, "import", "alerts"))]) == set()


def test_a_coupling_that_goes_away_owes_a_record_and_only_then() -> None:
    before = scan([Use("products.alerts.use"), Use("products.alerts.other")])
    assert check(before, scan([Use("products.alerts.use")])).expected_records() == set()
    assert check(before, scan([], ALERTS)).expected_records() == {RECORD}


@pytest.mark.parametrize(
    "use",
    [
        pytest.param(Use("products.alerts.again"), id="same spelling"),
        # BC3 (Dec 1): 0.3.0 keyed the record on the spelling, so each of these came back unseen.
        pytest.param(Use("products.alerts.again", symbol="products.billing.admin.secret"), id="internal alias"),
        pytest.param(Use("products.alerts.again", kind="dotted-path"), id="kind switch"),
        pytest.param(
            Use("products.alerts.again", origin="products.billing.logic", symbol="products.billing.logic"),
            id="module import",
        ),
        pytest.param(Use("products.alerts.again", origin="products.billing", symbol="products.billing"), id="package"),
    ],
)
def test_a_comeback_blocks_however_the_code_spells_the_coupling(use: Use) -> None:
    found = check(scan([], ALERTS), scan([use]), {RECORD}, {RECORD})
    assert hits(found, "comeback") == ["products.alerts.again"]


def test_a_use_of_another_object_of_the_same_module_is_no_comeback() -> None:
    found = check(scan([], ALERTS), scan([Use("products.alerts.again", origin=REFUND)]), {RECORD}, {RECORD})
    assert hits(found, "comeback") == []


def test_another_package_may_take_the_coupling() -> None:
    found = check(scan([], ALERTS), scan([Use("products.crm.use")]), {RECORD}, {RECORD})
    assert hits(found, "comeback") == []


def test_a_comeback_blocks_against_the_base_record_even_when_the_change_drops_it() -> None:
    other = Use("products.alerts.use", origin=REFUND)
    result = check(scan([other]), scan([other, Use("products.alerts.again")]), {RECORD}, set()).result()
    assert [hit.kind for hit in result.hits] == ["comeback"]
    assert result.missing_records == [RECORD]


def test_a_coupling_the_base_already_uses_does_not_block_again() -> None:
    # D129: a comeback that landed (by an exception, or outside the queue) blocks no later change.
    base = scan([Use("products.alerts.back")])
    found = check(base, scan([Use("products.alerts.back"), Use("products.alerts.more")]), {RECORD}, {RECORD})
    assert hits(found, "comeback") == []


def test_an_exception_lets_a_comeback_through_and_the_record_stays() -> None:
    found = check(scan([], ALERTS), scan([Use("products.alerts.again", allowed=True)]), {RECORD}, {RECORD})
    assert found.result().hits == []
    assert found.expected_records() == {RECORD}


def test_a_record_whose_object_is_gone_stays() -> None:
    assert check(scan([], ALERTS), scan([], ALERTS), {RECORD}, set()).result().missing_records == [RECORD]


def test_a_record_follows_its_object_through_a_module_rename() -> None:
    renames = {"products.billing.core_logic": "products.billing.logic"}
    moved = (SURFACE, "alerts", "products.billing.core_logic.secret")
    found = check(scan([], ALERTS), scan([Use("products.alerts.x", origin=moved[2])]), {RECORD}, {moved}, renames)
    assert found.expected_records() == {moved}
    assert hits(found, "comeback") == ["products.alerts.x"]


def test_a_record_follows_its_package_through_a_whole_package_rename() -> None:
    renames = {"products.notices": "products.alerts", "products.notices.use": "products.alerts.use"}
    before = scan([], ["products.alerts", "products.alerts.use"])
    after = scan([Use("products.notices.use")], ["products.notices"])
    found = check(before, after, {RECORD}, {RECORD}, renames)
    assert found.expected_records() == {(SURFACE, "notices", SECRET)}
    assert hits(found, "comeback") == ["products.notices.use"]


def test_a_renamed_use_mints_no_record_that_blocks_itself() -> None:
    renames = {"products.alerts.uses": "products.alerts.use"}
    before = scan([Use("products.alerts.use")])
    after = scan([Use("products.alerts.uses")])
    assert check(before, after, renames=renames).result().failed is False


TOOLS = "products.billing.tools"


@pytest.mark.parametrize(
    "after",
    [
        pytest.param(scan([Use("products.alerts.use", origin=TOOLS, symbol=TOOLS)]), id="module import"),
        pytest.param(scan([], ALERTS, present={("alerts", TOOLS)}), id="module import an export offers"),
    ],
)
def test_a_module_import_that_still_reaches_the_object_owes_no_record(after: RemovalScan) -> None:
    # `from products.billing.tools import helper` becomes `from products.billing import tools`. The
    # module covers the object, as a comeback reads it, so a record here would block its own code.
    found = check(scan([Use("products.alerts.use", origin=f"{TOOLS}.helper")]), after)
    assert found.expected_records() == set()
    assert not found.result().failed


def test_a_coupling_an_export_now_offers_leaves_no_record() -> None:
    # The change adds an export of `secret`: the row leaves public-surface for facade-bypass. The
    # coupling did not go away, so no record is owed.
    after = scan([], ALERTS, present={("alerts", SECRET)})
    assert check(scan([Use("products.alerts.use")]), after).expected_records() == set()


def test_a_record_the_change_adds_while_the_code_still_has_the_coupling_blocks() -> None:
    # BC6 (Dec 1): one change removes the last use and writes the record, another adds a use; each
    # passes alone. Merged, the head holds both, and nothing flagged it.
    base = scan([Use("products.alerts.other")])
    head = scan([Use("products.alerts.more")])
    assert hits(check(base, head, set(), {RECORD}), "record") == ["products.alerts.more"]
    # A record the base already holds, with the use landed past it, is no new contradiction.
    assert hits(check(head, head, {RECORD}, {RECORD}), "record") == []


@pytest.mark.parametrize(
    "before, after, blocked",
    [
        pytest.param([], [Use("products.clean.x")], ["products.clean.x"], id="first row"),
        pytest.param([Use("products.clean.x")], [Use("products.clean.x"), Use("products.clean.y")], [], id="dirty"),
        # An exception allows the base row, and the package still uses the other package: not zero.
        pytest.param([Use("products.clean.x", allowed=True)], [Use("products.clean.y")], [], id="all excepted"),
        # A row whose end the rule could not tell is no zero either.
        pytest.param([Use("products.clean.x", unresolved=True)], [Use("products.clean.y")], [], id="unknown base"),
        pytest.param([], [Use("products.clean.x", unresolved=True)], ["products.clean.x"], id="unknown head"),
        # A reviewed exception lets the first row in.
        pytest.param([], [Use("products.clean.x", allowed=True)], [], id="excepted head"),
    ],
)
def test_a_clean_package_stays_clean(before: list[Use], after: list[Use], blocked: list[str]) -> None:
    base = scan(before, ["products.clean.a"])
    assert hits(check(base, scan(after, ["products.clean.a"])), "clean") == blocked


def test_a_new_package_starts_at_zero() -> None:
    found = check(scan([Use("products.alerts.use")]), scan([Use("products.fresh.use")]))
    assert hits(found, "clean") == ["products.fresh.use"]


def test_a_dirty_file_moved_into_a_clean_package_blocks() -> None:
    # R4a: moves are never admitted.
    renames = {"products.clean.use": "products.alerts.use"}
    before = scan([Use("products.alerts.use")], ["products.clean.a"])
    after = scan([Use("products.clean.use")], ["products.alerts.b", "products.clean.a"])
    assert hits(check(before, after, renames=renames), "clean") == ["products.clean.use"]


def test_a_whole_package_rename_keeps_its_count_and_a_partial_one_does_not() -> None:
    whole = {"products.notices.use": "products.alerts.use", "products.notices": "products.alerts"}
    before = scan([Use("products.alerts.use")], ["products.alerts"])
    after = scan([Use("products.notices.use")], ["products.notices"])
    assert hits(check(before, after, renames=whole), "clean") == []
    # A crossing-free file moved out of a dirty package into a new one starts at zero there.
    partial = {"products.notices.tool": "products.alerts.tool"}
    before = scan([Use("products.alerts.use")], ["products.alerts.tool"])
    after = scan([Use("products.alerts.use"), Use("products.notices.tool")], [])
    assert hits(check(before, after, renames=partial), "clean") == ["products.notices.tool"]


def test_package_existence_reads_every_module_not_only_those_with_rows() -> None:
    before = scan([], ["products.clean.a"])
    assert hits(check(before, scan([Use("products.clean.x")])), "clean") == ["products.clean.x"]


def test_new_rows_nothing_blocks_are_listed_once_per_coupling() -> None:
    before = scan([Use("products.alerts.use")])
    after = scan([Use("products.alerts.use"), Use("products.alerts.more"), Use("products.alerts.more")])
    assert [row.source for row in check(before, after).result().new_rows] == ["products.alerts.more"]
