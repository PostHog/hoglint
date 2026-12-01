"""The four locks (hoglint/ledger/locks.py) on lock scans built by hand: what each lock blocks,
and each hole the Dec 1 review found, as a case of its own."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from hoglint.ledger.growth import Renames
from hoglint.ledger.locks import LockCheck, RecordKey
from hoglint.ledger.lockscan import LockRow, LockRule, LockScan

SURFACE = "public-surface"
MODELS = "model-crossings"
INTERNALS = "core-internals"
RULES = {
    SURFACE: LockRule(
        ("dst.symbol", "src.module", "edge.kind"), ("dst.symbol", "edge.kind", "src.package"), False, bypass=True
    ),
    MODELS: LockRule(
        ("dst.symbol", "src.module", "edge.label"), ("dst.symbol", "edge.label", "src.package"), True, origin=True
    ),
    # Core's names of product objects, judged at the origin: the rows lock D judges.
    INTERNALS: LockRule(
        ("dst.symbol", "src.module", "edge.kind"), ("dst.symbol", "edge.kind", "src.package"), False, origin=True
    ),
}
CHARGE = "products.billing.logic.charge"
REFUND = "products.billing.logic.refund"
OFFER = "products.billing.facade.charge"


@dataclass(frozen=True)
class Use:
    """One row: `module` uses `symbol` (an import of public-surface unless `rule` says else)."""

    module: str
    symbol: str = CHARGE
    offer: str = ""
    rule: str = SURFACE
    allowed: bool = False


def package_of(module: str) -> str:
    parts = module.split(".")
    if parts[0] == "products":
        return parts[1]
    if parts[:2] == ["core", "egress"]:
        return "egress"
    return "core"


def lock_scan(uses: list[Use], modules: list[str] | None = None) -> LockScan:
    """A scan with the rows of `uses`; every module a use names exists, and so do `modules`."""
    rows = []
    for at, use in enumerate(uses):
        package = package_of(use.module)
        kind = "query" if use.rule == MODELS else "import"
        rows.append(
            LockRow(
                rule=use.rule,
                identity=(use.symbol, use.module, kind),
                key=(use.symbol, kind, package),
                source=use.module,
                symbol=use.symbol,
                package=package,
                target=package_of(use.symbol),
                dst_module=use.symbol.rpartition(".")[0],
                offer=use.offer,
                core=package_of(use.module) in ("core", "egress"),
                allowed=use.allowed,
                path=use.module.replace(".", "/") + ".py",
                line=at + 1,
            )
        )
    packages: dict[str, list[str]] = {}
    for module in sorted({*(use.module for use in uses), *(modules or [])}):
        packages.setdefault(package_of(module), []).append(module)
    return LockScan(dict(RULES), rows, packages)


def check(
    before: list[Use],
    after: list[Use],
    renames: dict[str, str] | None = None,
    records: set[RecordKey] | None = None,
    head_records: set[RecordKey] | None = None,
    before_modules: list[str] | None = None,
    after_modules: list[str] | None = None,
) -> LockCheck:
    return LockCheck(
        lock_scan(before, before_modules),
        lock_scan(after, after_modules),
        Renames(renames or {}),
        records or set(),
        head_records if head_records is not None else set(),
    )


def hits(found: LockCheck, lock: str) -> list[str]:
    return sorted(hit.row.symbol + " @ " + hit.row.source for hit in found.result().hits if hit.lock == lock)


A_CASES = {
    # A new import of an internal name that the facade hands out to the same source: blocks.
    "a new bypass of an exact export": ([], [Use("products.alerts.logic", offer=OFFER)], 1),
    # A new import no export covers is a crossing, not a bypass.
    "a new crossing with no offer": ([], [Use("products.alerts.logic")], 0),
    # Codex hole 2: an old offered row in one module and a new row that the export does not reach
    # (another module, outside the audience) share a key. Only the new row's identity grew.
    "a new caller out of audience next to an old offered one": (
        [Use("products.alerts.logic", offer=OFFER)],
        [Use("products.alerts.logic", offer=OFFER), Use("products.alerts.tasks")],
        0,
    ),
    # Adding the export turns old rows into offered ones; nothing new was used.
    "an export added for old callers": ([Use("products.alerts.logic")], [Use("products.alerts.logic", offer=OFFER)], 0),
    # A swap inside one package keeps the key's count.
    "a swap inside one package": (
        [Use("products.alerts.logic", offer=OFFER)],
        [Use("products.alerts.tasks", offer=OFFER)],
        0,
    ),
    # A second use in the same module grows the identity.
    # Replay, Nov (duplicates): a module that already imports the name imports it once more, in
    # a function. The coupling is not new; only its statements grew.
    "a duplicate of a bypass the module already has": (
        [Use("products.alerts.logic", offer=OFFER)],
        [Use("products.alerts.logic", offer=OFFER), Use("products.alerts.logic", offer=OFFER)],
        0,
    ),
    # A second module of the package takes the name, while the first keeps it: a new coupling,
    # also when the first module had two statements of it.
    "a new module next to a duplicated old one": (
        [Use("products.alerts.logic", offer=OFFER), Use("products.alerts.logic", offer=OFFER)],
        [Use("products.alerts.logic", offer=OFFER), Use("products.alerts.tasks", offer=OFFER)],
        1,
    ),
}


@pytest.mark.parametrize("case", A_CASES)
def test_lock_a_blocks_a_new_use_that_bypasses_an_exact_export(case: str) -> None:
    before, after, blocked = A_CASES[case]
    assert len(hits(check(before, after), "A")) == blocked


def test_lock_a_admits_a_pure_rename_and_blocks_a_use_the_rename_brings_along() -> None:
    moved = {"products.crm.logic": "products.alerts.logic"}
    before = [Use("products.alerts.logic", offer=OFFER)]
    assert hits(check(before, [Use("products.crm.logic", offer=OFFER)], moved), "A") == []
    refund = Use("products.crm.logic", REFUND, offer="products.billing.facade.refund")
    grown = [Use("products.crm.logic", offer=OFFER), refund]
    assert hits(check(before, grown, moved), "A") == [f"{REFUND} @ products.crm.logic"]


B_CASES = {
    # A package with no crossing at the base takes its first.
    "a clean package's first crossing": ([], [Use("products.alerts.logic")], ["products.alerts.logic"], {}, 1),
    # A dirty package that takes one more is no case of lock B.
    "a dirty package's next crossing": (
        [Use("products.alerts.logic")],
        [Use("products.alerts.logic"), Use("products.alerts.tasks", REFUND)],
        [],
        {},
        0,
    ),
    # A package that is new at the head starts at zero.
    "a new package's first crossing": ([], [Use("products.fresh.logic")], [], {}, 1),
    # R4a: a dirty file moved into a clean package that exists at the base is no admitted move.
    "a dirty file moved into a clean package": (
        [Use("products.crm.util")],
        [Use("products.alerts.util")],
        ["products.alerts.logic", "products.crm.logic"],
        {"products.alerts.util": "products.crm.util"},
        1,
    ),
    # Codex: a package that exists at the base with no rows keeps its own zero, also when a whole
    # dirty package moves into it. Existence read from rows alone would make it new and inherit.
    "a dirty package merged into a clean one": (
        [Use("products.crm.util")],
        [Use("products.alerts.util")],
        ["products.alerts.logic"],
        {"products.alerts.util": "products.crm.util"},
        1,
    ),
    # Codex: a crossing-free file moved out of a dirty product into a new one does not carry the
    # dirty product's count, so a crossing added there blocks.
    "a clean file moved into a new package, then a crossing": (
        [Use("products.crm.logic")],
        [Use("products.crm.logic"), Use("products.fresh.util")],
        ["products.crm.util"],
        {"products.fresh.util": "products.crm.util"},
        1,
    ),
}


@pytest.mark.parametrize("case", B_CASES)
def test_lock_b_keeps_a_clean_package_clean(case: str) -> None:
    before, after, before_modules, renames, blocked = B_CASES[case]
    assert len(hits(check(before, after, renames, before_modules=before_modules), "B")) == blocked


def test_lock_b_lets_a_whole_package_rename_keep_its_count() -> None:
    before = [Use("products.crm.logic"), Use("products.crm.util", REFUND)]
    after = [Use("products.sales.logic"), Use("products.sales.util", REFUND)]
    modules = ["products.crm", "products.crm.logic", "products.crm.util"]
    renamed = {"products.sales.logic": "products.crm.logic", "products.sales.util": "products.crm.util"}
    # An empty `__init__.py` is no rename candidate for git, so the package module is matched by name.
    found = check(before, after, renamed, before_modules=modules, after_modules=["products.sales"])
    assert hits(found, "B") == []


def test_lock_b_reads_package_existence_from_all_modules() -> None:
    # Codex: crm keeps a module, so it is not gone, and the moved file's new package is no rename
    # of it. Existence read from rows alone would see crm gone and pass the new package.
    before = [Use("products.crm.logic")]
    after = [Use("products.sales.logic")]
    found = check(
        before,
        after,
        {"products.sales.logic": "products.crm.logic"},
        before_modules=["products.crm.models"],
        after_modules=["products.crm.models"],
    )
    assert hits(found, "B") == [f"{CHARGE} @ products.sales.logic"]


def record(symbol: str, package: str, rule: str = SURFACE) -> RecordKey:
    return rule, (symbol, "import", package)


def test_lock_c_records_a_key_that_goes_to_zero_and_only_then() -> None:
    gone = check([Use("products.alerts.logic")], [])
    assert gone.result().expected_records == {record(CHARGE, "alerts")}
    assert gone.result().missing_records == [record(CHARGE, "alerts")]
    lowered = check([Use("products.alerts.logic"), Use("products.alerts.tasks")], [Use("products.alerts.logic")])
    assert lowered.result().expected_records == set()


def test_lock_c_keeps_no_record_for_a_ledgered_rule() -> None:
    found = check([Use("products.alerts.logic", rule=MODELS)], [])
    assert found.result().expected_records == set()


def test_lock_c_blocks_a_comeback_against_the_base_record() -> None:
    base_record = {record(CHARGE, "alerts")}
    found = check([], [Use("products.alerts.logic")], records=base_record, head_records=base_record)
    assert hits(found, "C") == [f"{CHARGE} @ products.alerts.logic"]


def test_lock_c_blocks_no_row_the_base_already_had() -> None:
    # Replay, Nov: once a comeback landed, every later change blocked on it. A comeback is a key
    # with a record that goes from no rows at the base to rows at the head.
    base_record = {record(CHARGE, "alerts")}
    landed = [Use("products.alerts.logic")]
    later = check(
        landed, [*landed, Use("products.alerts.tasks", REFUND)], records=base_record, head_records=base_record
    )
    assert hits(later, "C") == []


def test_lock_c_retention_is_judged_against_the_base_ledger() -> None:
    # Codex: deleting the record and restoring the crossing in one change fails twice: the
    # comeback blocks, and the record is missing from the head ledger.
    base_record = {record(CHARGE, "alerts")}
    found = check([], [Use("products.alerts.logic")], records=base_record, head_records=set())
    result = found.result()
    assert hits(found, "C") == [f"{CHARGE} @ products.alerts.logic"]
    assert result.missing_records == [record(CHARGE, "alerts")]


def test_lock_c_keeps_a_dormant_record() -> None:
    dormant = {record("products.gone.logic.old", "alerts")}
    found = check([], [], records=dormant, head_records=dormant)
    assert found.result().expected_records == dormant
    assert found.result().missing_records == []


def test_lock_c_lets_a_reviewed_exception_allow_a_comeback_and_keeps_the_record() -> None:
    base_record = {record(CHARGE, "alerts")}
    found = check([], [Use("products.alerts.logic", allowed=True)], records=base_record, head_records=base_record)
    assert hits(found, "C") == []
    assert found.result().expected_records == base_record


def test_lock_c_translates_a_rename_before_it_records_a_disappearance() -> None:
    # Codex: the target module is renamed and still used. No record is minted, so nothing blocks
    # the renamed live key.
    renamed = {"products.billing.charges": "products.billing.logic"}
    after = [Use("products.alerts.logic", "products.billing.charges.charge")]
    found = check([Use("products.alerts.logic")], after, renamed)
    assert found.result().expected_records == set()
    assert hits(found, "C") == []


def test_lock_c_moves_a_record_with_its_target_module() -> None:
    renamed = {"products.billing.charges": "products.billing.logic"}
    base_record = {record(CHARGE, "alerts")}
    after = [Use("products.alerts.logic", "products.billing.charges.charge")]
    found = check([], after, renamed, records=base_record)
    assert found.result().expected_records == {record("products.billing.charges.charge", "alerts")}
    assert hits(found, "C") == ["products.billing.charges.charge @ products.alerts.logic"]


def core(module: str, offer: str = "") -> Use:
    """A row lock D judges: core module `module` names `charge`, judged at the origin."""
    return Use(module, offer=offer, rule=INTERNALS)


D_CASES = {
    # Core takes a product internal it did not use.
    "a new core crossing": ([], [core("core.api")], {}, 1),
    # A core module renamed inside core keeps its crossing.
    "a rename inside core": ([core("core.api")], [core("core.views")], {"core.views": "core.api"}, 0),
    # Codex: a product file moved into core brings a product's crossing into core.
    "a product file moved into core": (
        [Use("products.alerts.util")],
        [core("core.util")],
        {"core.util": "products.alerts.util"},
        1,
    ),
    # A core file moved into a separately named core package was core at the base too.
    "a core file moved into a named core package": (
        [core("core.util")],
        [core("core.egress.util")],
        {"core.egress.util": "core.util"},
        0,
    ),
    # Replay, Nov (PostHog #128210, #138045): core imported a product object through a core
    # re-export, which makes no public-surface row, then from the product's path, which does. At
    # the origin it is one coupling, so the new public-surface row takes nothing new.
    "a core re-export respelled to the product path": ([core("core.api")], [core("core.api"), Use("core.api")], {}, 0),
    # Replay, Nov (duplicates): a core module that already names the object names it once more.
    "a duplicate of a core crossing the module already has": (
        [core("core.api")],
        [core("core.api"), core("core.api")],
        {},
        0,
    ),
    # A new use of a core re-export of a product internal is a new coupling at the origin.
    "a new use of a core re-export": ([core("core.models")], [core("core.models"), core("core.views")], {}, 1),
    # An object the facade hands to core is no internal, whatever module core names it through.
    "a new use of a core re-export of an exported object": ([], [core("core.views", offer=OFFER)], {}, 0),
}


@pytest.mark.parametrize("case", D_CASES)
def test_lock_d_blocks_a_new_product_internal_in_core(case: str) -> None:
    before, after, renames, blocked = D_CASES[case]
    assert len(hits(check(before, after, renames), "D")) == blocked


def test_an_exception_for_public_surface_allows_the_same_core_coupling_for_lock_d() -> None:
    # One coupling, one exception: core-internals reads the core import public-surface reports.
    found = check([], [Use("core.api", allowed=True), core("core.api")])
    assert hits(found, "D") == []


def test_a_core_coupling_lock_d_blocks_is_not_listed_as_a_passing_new_crossing() -> None:
    # public-surface reports the import that core-internals judges: one coupling, blocked once.
    result = check([], [Use("core.api"), core("core.api")]).result()
    assert "D" in {hit.lock for hit in result.hits}
    assert result.new_crossings == []


def test_rows_an_exception_allows_count_for_no_lock() -> None:
    found = check(
        [], [Use("products.alerts.logic", offer=OFFER, allowed=True), Use("core.api", rule=INTERNALS, allowed=True)]
    )
    assert found.result().hits == []
