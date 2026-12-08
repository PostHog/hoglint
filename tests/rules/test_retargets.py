"""Retarget admission: a target renamed or split on the target side is no code growth for its
importers, and nothing else that changes a line's target passes as one (growth.py)."""

from __future__ import annotations

import json
import dataclasses
from pathlib import Path

import pytest

from hoglint.ledger.growth import AttributionCheck, CoreSymbols, Renames, Retargets
from hoglint.ledger.records import StoredFindings
from hoglint.ledger.scan import ScanSummary
from hoglint.model import FindingStatus

from rules.test_compare import FILES, finding, git_in, hoglint, needs_extractor, write_files

RULE = "public-surface"
IDENTITY = ("dst.symbol", "src.module", "edge.kind")
MODULES = frozenset(
    {
        *("logic", "billing", "billing.logic", "billing.cards", "payments", "payments.secret", "alerts.logic", "crm.x"),
        *("products", "products.billing", "products.billing.logic", "products.payments"),
    }
)
# Modules defined by an `__init__.py`.
PACKAGES = frozenset({"products", "products.billing", "products.payments"})
CHARGE, CARD, BANK = "billing.logic.charge", "billing.logic.charge_card", "billing.logic.charge_bank"
ALERTS, CRM = "alerts.logic", "crm.x"


def scan(lines: dict[tuple[str, ...], int]) -> ScanSummary:
    """Lines of a rule whose identity is (target, source module, edge kind), or the columns a test
    names, grown by target."""
    summary = ScanSummary(schema=1, lines={(RULE, key): n for key, n in lines.items()}, growth={RULE: (0,)})
    summary.findings = StoredFindings.of([finding(key) for key in summary.lines])
    return summary


def judge(
    base: dict,
    head: dict,
    base_names: set[str],
    head_names: set[str],
    renames: dict[str, str] | None = None,
    identity: tuple[str, ...] = IDENTITY,
) -> tuple[int, int]:
    """(code growth keys, retarget keys) of the change from `base` to `head`."""
    symbols = (
        CoreSymbols(frozenset(base_names), MODULES, PACKAGES),
        CoreSymbols(frozenset(head_names), MODULES, PACKAGES),
    )
    retargets = Retargets({RULE: identity}, lambda: symbols)
    head_scan = scan(head)
    result = AttributionCheck(scan(base), head_scan, head_scan, Renames(renames or {}), None, retargets).run()
    return len(result.code_growth), len(result.retargets)


@pytest.mark.parametrize(
    ("base", "head", "base_names", "head_names", "renames", "expected"),
    [
        # charge renamed to charge_card, the importer follows
        ({(CHARGE, ALERTS, "import"): 1}, {(CARD, ALERTS, "import"): 1}, {CHARGE}, {CARD}, {}, (0, 1)),
        # split in two, the importer uses one half
        ({(CHARGE, ALERTS, "import"): 1}, {(CARD, ALERTS, "import"): 1}, {CHARGE}, {CARD, BANK}, {}, (0, 1)),
        # split in two, an importer that used it twice uses each half once
        (
            {(CHARGE, ALERTS, "import"): 2},
            {(CARD, ALERTS, "import"): 1, (BANK, ALERTS, "import"): 1},
            {CHARGE},
            {CARD, BANK},
            {},
            (0, 2),
        ),
        # moved to another module of the same package directory
        (
            {(CHARGE, ALERTS, "import"): 1},
            {("billing.cards.charge", ALERTS, "import"): 1},
            {CHARGE},
            {"billing.cards.charge"},
            {},
            (0, 1),
        ),
        # moved from the package initializer into a module of that package
        (
            {("products.billing.charge", ALERTS, "import"): 1},
            {("products.billing.logic.charge", ALERTS, "import"): 1},
            {"products.billing.charge"},
            {"products.billing.logic.charge"},
            {},
            (0, 1),
        ),
        # renamed in a file git renamed too
        (
            {(CHARGE, ALERTS, "import"): 1},
            {("billing.cards.charge_card", ALERTS, "import"): 1},
            {CHARGE},
            {"billing.cards.charge_card"},
            {"billing.cards": "billing.logic"},
            (0, 1),
        ),
    ],
    ids=[
        "rename",
        "split, one half used",
        "split, both halves",
        "sibling module",
        "out of the package initializer",
        "file renamed",
    ],
)
def test_a_target_renamed_or_split_is_a_retarget(
    base: dict, head: dict, base_names: set[str], head_names: set[str], renames: dict, expected: tuple[int, int]
) -> None:
    assert judge(base, head, base_names, head_names, renames) == expected


@pytest.mark.parametrize(
    ("base", "head", "base_names", "head_names", "renames"),
    [
        # an unrelated symbol another module used is deleted in the same change; the importer
        # takes up a new one
        (
            {(CHARGE, ALERTS, "import"): 1, ("billing.logic.old_helper", CRM, "import"): 1},
            {(CHARGE, ALERTS, "import"): 1, ("billing.logic.secret", ALERTS, "import"): 1},
            {CHARGE, "billing.logic.old_helper"},
            {CHARGE, "billing.logic.secret"},
            {},
        ),
        # the importer drops a deleted symbol for one that existed before
        (
            {(CHARGE, ALERTS, "import"): 1},
            {("billing.logic.refund", ALERTS, "import"): 1},
            {CHARGE, "billing.logic.refund"},
            {"billing.logic.refund"},
            {},
        ),
        # the new target sits in another package directory
        (
            {(CHARGE, ALERTS, "import"): 1},
            {("payments.secret.sauce", ALERTS, "import"): 1},
            {CHARGE},
            {"payments.secret.sauce"},
            {},
        ),
        # more uses than before
        ({(CHARGE, ALERTS, "import"): 1}, {(CARD, ALERTS, "import"): 2}, {CHARGE}, {CARD}, {}),
        # split in two, an importer that used it once now uses both halves
        (
            {(CHARGE, ALERTS, "import"): 1},
            {(CARD, ALERTS, "import"): 1, (BANK, ALERTS, "import"): 1},
            {CHARGE},
            {CARD, BANK},
            {},
        ),
        # the old target is still there: a swap to a new symbol, not a rename
        ({(CHARGE, ALERTS, "import"): 1}, {(CARD, ALERTS, "import"): 1}, {CHARGE}, {CHARGE, CARD}, {}),
        # the new target is no core symbol (a constant): the base cannot tell it was absent
        ({(CHARGE, ALERTS, "import"): 1}, {("billing.logic.LIMIT", ALERTS, "import"): 1}, {CHARGE}, set(), {}),
        # the gone target was no core symbol
        ({("billing.logic.LIMIT", ALERTS, "import"): 1}, {(CARD, ALERTS, "import"): 1}, set(), {CARD}, {}),
        # another edge kind
        ({(CHARGE, ALERTS, "import"): 1}, {(CARD, ALERTS, "reference"): 1}, {CHARGE}, {CARD}, {}),
        # a top-level module: its package directory is the whole repo
        (
            {("logic.charge", ALERTS, "import"): 1},
            {("logic.charge_card", ALERTS, "import"): 1},
            {"logic.charge"},
            {"logic.charge_card"},
            {},
        ),
        # a file renamed into another package directory carries no symbol rename with it
        (
            {(CHARGE, ALERTS, "import"): 1},
            {("payments.secret.charge_card", ALERTS, "import"): 1},
            {CHARGE},
            {"payments.secret.charge_card"},
            {"payments.secret": "payments.logic"},
        ),
        # defs of two package initializers: `products/billing/__init__.py` and
        # `products/payments/__init__.py` share the parent `products`, not a package directory
        (
            {("products.billing.charge", ALERTS, "import"): 1},
            {("products.payments.charge_card", ALERTS, "import"): 1},
            {"products.billing.charge"},
            {"products.payments.charge_card"},
            {},
        ),
    ],
    ids=[
        "unrelated deletion pays for a new import",
        "existing target",
        "other package directory",
        "more uses",
        "split, both halves from one use",
        "old target kept",
        "new target no symbol",
        "old target no symbol",
        "other edge kind",
        "top-level module",
        "renamed file elsewhere",
        "another package initializer",
    ],
)
def test_a_new_crossing_never_passes_as_a_retarget(
    base: dict, head: dict, base_names: set[str], head_names: set[str], renames: dict
) -> None:
    code, retargets = judge(base, head, base_names, head_names, renames)
    assert code >= 1
    assert retargets == 0


@pytest.mark.parametrize(
    ("identity", "lost", "gained"),
    [
        (("dst.symbol",), (CHARGE,), (CARD,)),
        (("dst.symbol", "edge.kind"), (CHARGE, "import"), (CARD, "import")),
    ],
    ids=["target alone", "target and edge kind"],
)
def test_a_line_with_no_source_module_never_passes_as_a_retarget(
    identity: tuple[str, ...], lost: tuple[str, ...], gained: tuple[str, ...]
) -> None:
    """`crm.x` used `charge`, which is deleted; `alerts.logic` takes up the new `charge_card`. With no
    source module in the identity the two lines cannot be told apart by importer, so the deletion
    must not pay for the new use (PR #41 review round 1, item 1)."""
    assert judge({lost: 1}, {gained: 1}, {CHARGE}, {CARD}, identity=identity) == (1, 0)


def test_a_new_target_an_exception_allows_still_spends_the_lost_lines() -> None:
    """`alerts.logic` used `charge` once and now uses both halves of its split. An exception allows
    the `charge_card` use; the `charge_bank` use must still fail, as one lost line cannot pay for
    two (PR #41 review round 1, item 3)."""
    base = scan({(CHARGE, ALERTS, "import"): 1})
    head = scan({(CARD, ALERTS, "import"): 1, (BANK, ALERTS, "import"): 1})
    card = (RULE, (CARD, ALERTS, "import"))
    head.findings = StoredFindings.of(
        [
            dataclasses.replace(finding(line), status=FindingStatus.ALLOWED) if line == card else finding(line)
            for line in head.lines
        ]
    )
    symbols = (CoreSymbols(frozenset({CHARGE}), MODULES), CoreSymbols(frozenset({CARD, BANK}), MODULES))
    retargets = Retargets({RULE: IDENTITY}, lambda: symbols)
    result = AttributionCheck(base, head, head, Renames({}), None, retargets).run()
    assert [item.key for item in result.excepted] == [(CARD,)]
    assert [item.key for item in result.code_growth] == [(BANK,)]
    assert result.retargets == []


def test_forward_reads_the_rename_map_once_per_renames() -> None:
    """`old_target_group` asks `forward` per lost line; each call rebuilt the inverse map, 3 CPU s
    for 30,000 lookups over 3,000 renames (PR #41 review round 1, item 5). The inverse is built
    with the object, so `forward` never reads `head_to_base` again."""
    renames = Renames({"billing.cards": "billing.logic"})
    renames.head_to_base = {}
    assert [renames.forward(name) for name in (CHARGE, "billing.logic", "crm.x.y")] == [
        "billing.cards.charge",
        "billing.cards",
        "crm.x.y",
    ]


def test_the_symbols_are_built_only_when_a_grown_line_has_a_lost_line_beside_it() -> None:
    """A new import with no lost line of its source module needs no graph."""

    def never() -> tuple[CoreSymbols, CoreSymbols]:
        raise AssertionError("built the core symbols")

    head = scan({(CHARGE, ALERTS, "import"): 1, (CARD, CRM, "import"): 1})
    check = AttributionCheck(
        scan({(CHARGE, ALERTS, "import"): 1}), head, head, Renames({}), None, Retargets({RULE: IDENTITY}, never)
    )
    assert len(check.run().code_growth) == 1


RENAMED = {
    "products/billing/logic.py": "def charge_card():\n    return 1\n",
    "products/billing/facade.py": "from products.billing.logic import charge_card\n",
    "products/billing/util.py": "from products.billing.logic import charge_card\n",
    "products/alerts/logic.py": "from products.billing.logic import charge_card\n",
    "core/api.py": "from products.billing.facade import charge_card\n",
}


def committed_base(repo: Path) -> None:
    write_files(repo, FILES)
    git_in(repo, "init", "-q")
    assert hoglint(repo, "check", "--write-ledger", "--record-growth").returncode == 0
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    git_in(repo, "branch", "base")


@needs_extractor
def test_a_target_renamed_with_its_importers_passes_compare_for_review(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    committed_base(repo)
    write_files(repo, RENAMED)
    written = hoglint(repo, "check", "--write-ledger")
    assert written.returncode == 0, written.stdout + written.stderr
    assert "moved  public-surface\tproducts.billing.logic.charge_card\tproducts.alerts.logic" in written.stdout
    git_in(repo, "add", "-A")
    compared = hoglint(repo, "compare", "--base", "base", "--json")
    assert compared.returncode == 0, compared.stdout + compared.stderr
    rows = json.loads(compared.stdout)["sections"]["admitted_retargets"]["items"]
    assert [row["key"] for row in rows] == [["products.billing.logic.charge_card"]]


@needs_extractor
def test_a_target_renamed_with_the_old_name_kept_as_an_alias_passes_compare(tmp_path: Path) -> None:
    """No importer changes: each still names `charge`, an alias of `charge_card` in the head."""
    repo = tmp_path / "repo"
    committed_base(repo)
    write_files(repo, {"products/billing/logic.py": "def charge_card():\n    return 1\n\n\ncharge = charge_card\n"})
    written = hoglint(repo, "check", "--write-ledger")
    assert written.returncode == 0, written.stdout + written.stderr
    git_in(repo, "add", "-A")
    compared = hoglint(repo, "compare", "--base", "base")
    assert compared.returncode == 0, compared.stdout + compared.stderr
    assert "code growth" not in compared.stdout


@needs_extractor
def test_a_new_crossing_beside_a_rename_still_fails_compare(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    committed_base(repo)
    write_files(
        repo,
        {
            **RENAMED,
            "products/payments/__init__.py": "",
            "products/payments/logic.py": "def secret():\n    return 2\n",
            "products/alerts/logic.py": "from products.payments.logic import secret\n",
        },
    )
    refused = hoglint(repo, "check", "--write-ledger")
    assert refused.returncode == 1
    assert "products.payments.logic.secret" in refused.stdout
    assert hoglint(repo, "check", "--write-ledger", "--record-growth").returncode == 0
    git_in(repo, "add", "-A")
    compared = hoglint(repo, "compare", "--base", "base")
    assert compared.returncode == 1
    assert "code growth (fails) (1)\n  public-surface products.payments.logic.secret: 0 -> 1" in compared.stdout


@needs_extractor
def test_compare_json_lists_the_rows_a_person_reviews_when_the_change_passes(tmp_path: Path) -> None:
    """A file moved into another product passes compare, and CI must still find its row (the
    Dec 8 review, finding 8); a retarget the same."""
    repo = tmp_path / "repo"
    committed_base(repo)
    git_in(repo, "mv", "products/billing/util.py", "products/alerts/util.py")
    assert hoglint(repo, "check", "--write-ledger").returncode == 0
    git_in(repo, "add", "-A")
    moved = json.loads(hoglint(repo, "compare", "--base", "base", "--json").stdout)
    assert (moved["exit_code"], moved["review_required"]) == (0, True)
    assert moved["review"] == [
        {"rule": "public-surface", "key": ["products.billing.logic.charge"], "from": 1, "to": 2, "why": "move"}
    ]
    git_in(repo, "reset", "-q", "--hard")
    write_files(repo, RENAMED)
    assert hoglint(repo, "check", "--write-ledger").returncode == 0
    git_in(repo, "add", "-A")
    retargeted = json.loads(hoglint(repo, "compare", "--base", "base", "--json").stdout)
    assert (retargeted["exit_code"], retargeted["review_required"]) == (0, True)
    assert [row["why"] for row in retargeted["review"]] == ["retarget"]
    git_in(repo, "commit", "-qm", "retarget")
    clean = json.loads(hoglint(repo, "compare", "--base", "HEAD", "--json").stdout)
    assert (clean["review_required"], clean["review"]) == (False, [])
