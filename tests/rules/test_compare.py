from __future__ import annotations

import os
import sys
import json
import time
import shlex
import shutil
import signal
import textwrap
import subprocess
from pathlib import Path

import pytest

from hoglint.cli import ENGINE_LOCATORS, RUN_INSTALLED, BaseEngines, CompareBase, EngineInstalls, LockPin, Snapshots
from hoglint.compare import Comparer, CompareReport, RawPolicy, Scans
from hoglint.config.model import DEFAULT_INSTALL
from hoglint.facts import find_binary
from hoglint.ledger.envelope import NATIVE, EngineError, EngineSources, Envelope
from hoglint.ledger.file import LedgerFile, LineKey
from hoglint.ledger.growth import AttributionCheck, Renames
from hoglint.ledger.records import FindingRecord, IncompleteRecord, StoredFindings
from hoglint.ledger.scan import GrowthColumns, ScanSummary
from hoglint.model import FindingStatus, IncompleteCause, IncompleteKind
from hoglint.native import bridge
from native.require import native_required

RULE = "model-crossings"
# Identity (target, consumer module, shape); growth by (target, shape).
GROWTH: dict[str, GrowthColumns] = {RULE: (0, 2)}


def coupling(key: tuple[str, str, str]) -> tuple[str, str, str, str, tuple[str, ...]]:
    """The coupling behind a model-crossings line: the rule, both ends, the edge kind, the shape label."""
    return RULE, key[1], key[0], "reference", (key[2],)


def finding(key: LineKey) -> FindingRecord:
    return FindingRecord(key[0], key[1], FindingStatus.NEW, None, (), "", (), True, False)


def scan(lines: dict[tuple[str, str, str], int], envelope: Envelope | None = None) -> ScanSummary:
    summary = ScanSummary(
        envelope=envelope or Envelope(),
        schema=1,
        lines={(RULE, key): count for key, count in lines.items()},
        growth=GROWTH,
    )
    summary.findings = StoredFindings.of([finding(key) for key in summary.lines])
    summary.couplings = {coupling(key): count for key, count in lines.items()}
    summary.witnesses = {(RULE, key): [coupling(key)] for key in lines}
    return summary


INVOICE = "billing.models.Invoice"
MOVED = {"alerts.util": "billing.util"}
MOVED_BACK = {"billing.util": "alerts.util"}


@pytest.mark.parametrize(
    ("base", "head_base", "renames", "base_use", "code", "admitted"),
    [
        # a consumer split in two keeps the sum per (target, shape): no growth
        (
            {(INVOICE, "core.a", "write"): 2},
            {(INVOICE, "core.b", "write"): 1, (INVOICE, "core.c", "write"): 1},
            {},
            "write",
            0,
            0,
        ),
        # a new use is code growth
        ({(INVOICE, "core.a", "write"): 1}, {(INVOICE, "core.a", "write"): 2}, {}, "write", 1, 0),
        # a consumer swap: one use leaves, another arrives on the same key; passes on purpose
        ({(INVOICE, "core.a", "write"): 1}, {(INVOICE, "core.b", "write"): 1}, {}, "write", 0, 0),
        # moved into a product: the same coupling existed under the old module name
        ({}, {(INVOICE, "alerts.util", "write"): 1}, MOVED, "write", 0, 1),
        # a move that brings a new use along fails
        ({}, {(INVOICE, "alerts.util", "write"): 2}, MOVED, "write", 1, 0),
        # a move that also turns an annotation into a write fails (adversary fixture fx3)
        ({}, {(INVOICE, "alerts.util", "write"): 1}, MOVED, "annotation", 1, 0),
    ],
)
def test_growth_by_attribution_and_move_admission(
    base: dict, head_base: dict, renames: dict[str, str], base_use: str, code: int, admitted: int
) -> None:
    base_scan = scan(base)
    base_scan.couplings[coupling((INVOICE, "billing.util", base_use))] = 1
    head_base_scan = scan(head_base)
    result = AttributionCheck(base_scan, head_base_scan, head_base_scan, Renames(renames)).run()
    assert (len(result.code_growth), len(result.admitted_moves)) == (code, admitted)


def test_a_witness_coupling_the_head_scan_did_not_count_makes_compare_undecided() -> None:
    """A witness under a key neither scan counted would pass as existed (0 >= 0). Compare reports
    the base engine's scan of the head as failed (exit 3: not judged) and admits nothing."""
    moved = (INVOICE, "alerts.util", "write")
    head_base = scan({moved: 1})
    head_base.witnesses = {(RULE, moved): [coupling((INVOICE, "alerts.util", "annotation"))]}
    scans = Scans(head=head_base, base=scan({}), head_base=head_base)
    ledger = LedgerFile(lines={}, exists=True)
    policy = RawPolicy({"rules": {RULE: {"primitive": "use-shape"}}}, [])
    report = Comparer(scans, ledger, ledger, policy, policy, set(), Renames(MOVED)).report()
    assert report.growth.admitted_moves == []
    assert "did not count it" in report.base_failure
    assert report.exit_code(head_failed=False) == 3


def unresolved(name: str) -> IncompleteRecord:
    """An unresolved import as the head's run stores it: inherited until compare attributes it."""
    return IncompleteRecord(
        RULE,
        "core.api",
        f"{name} names nothing",
        IncompleteCause.INHERITED,
        ("core.api",),
        name,
        IncompleteKind.UNRESOLVED,
        "core/api.py",
        1,
    )


@pytest.mark.parametrize(
    ("head", "code", "verdict"),
    [
        # the head adds an unresolved import to base code: it blocks, whatever the base engine did
        (
            [unresolved("old"), unresolved("new")],
            2,
            "cannot be decided: the base engine could not run; 1 new unknowns.",
        ),
        # the head adds nothing: the change is not judged
        ([unresolved("old")], 3, "was not judged: the base engine could not run."),
    ],
    ids=["head introduces", "head introduces nothing"],
)
def test_a_base_engine_failure_never_hides_an_unknown_the_head_introduces(
    head: list[IncompleteRecord], code: int, verdict: str
) -> None:
    scans = Scans(head=ScanSummary(incomplete=head), base_head=ScanSummary(incomplete=[unresolved("old")]))
    scans.fail_base_engine("the base engine stopped")
    ledger = LedgerFile(lines={}, exists=True)
    policy = RawPolicy({"rules": {RULE: {"primitive": "use-shape"}}}, [])
    report = Comparer(scans, ledger, ledger, policy, policy, set(), Renames({})).report()
    assert not scans.head.blocks()
    assert report.exit_code(scans.head.failed(), scans.head.blocks()) == code
    assert report.verdict(code) == f"hoglint compare: the change {verdict}"
    assert report.base_failure_line() == "base engine could not run (not judged): the base engine stopped"
    # a failing head check is an answer about the code too
    assert report.exit_code(head_failed=True) == (2 if code == 2 else 1)


# Growth by (target, consumer's package, shape): the package is derived from the consumer module.
GROWTH_BY_PACKAGE: dict[str, GrowthColumns] = {RULE: (0, ("package", 1), 2)}
PACKAGES = {
    "alerts.a": "alerts",
    "alerts.b": "alerts",
    "crm.b": "crm",
    "alerts.util": "alerts",
    "billing.util": "billing",
}


def package_scan(lines: dict[tuple[str, str, str], int]) -> ScanSummary:
    summary = scan(lines)
    summary.growth = GROWTH_BY_PACKAGE
    summary.labels = {"package": {key[1]: PACKAGES[key[1]] for key in lines}}
    return summary


@pytest.mark.parametrize(
    ("base", "head_base", "renames", "code", "admitted"),
    [
        # a coupling removed in one product never pays for a new one in another
        ({(INVOICE, "alerts.a", "write"): 1}, {(INVOICE, "crm.b", "write"): 1}, {}, 1, 0),
        # the same swap inside one product passes
        ({(INVOICE, "alerts.a", "write"): 1}, {(INVOICE, "alerts.b", "write"): 1}, {}, 0, 0),
        # a module moved inside a product passes
        ({(INVOICE, "alerts.a", "write"): 1}, {(INVOICE, "alerts.b", "write"): 1}, {"alerts.b": "alerts.a"}, 0, 0),
        # a module moved to another product with its couplings is an admitted move
        ({(INVOICE, "alerts.util", "write"): 1}, {(INVOICE, "billing.util", "write"): 1}, MOVED_BACK, 0, 1),
        # a new use bundled into that move fails
        ({(INVOICE, "alerts.util", "write"): 1}, {(INVOICE, "billing.util", "write"): 2}, MOVED_BACK, 1, 0),
    ],
)
def test_growth_is_judged_per_source_package(
    base: dict, head_base: dict, renames: dict[str, str], code: int, admitted: int
) -> None:
    head_base_scan = package_scan(head_base)
    result = AttributionCheck(package_scan(base), head_base_scan, head_base_scan, Renames(renames)).run()
    assert (len(result.code_growth), len(result.admitted_moves)) == (code, admitted)


@pytest.mark.parametrize(
    ("head_lines", "head_envelope", "rule_growth", "shrink", "causes"),
    [
        # better detection finds old debt: rule growth, listed, passes
        ({"write": 1, "lock": 1}, Envelope(engine="new"), [("lock", 0, 1)], [], []),
        # a new engine no longer sees debt the head code still has
        ({}, Envelope(engine="new"), [], [("write", 1, 0)], ["scanner"]),
        # a policy change does the same
        ({}, Envelope(policy="new"), [], [("write", 1, 0)], ["policy"]),
    ],
)
def test_engine_and_policy_changes_list_growth_and_shrink_with_their_cause(
    head_lines: dict[str, int], head_envelope: Envelope, rule_growth: list, shrink: list, causes: list[str]
) -> None:
    head_base = scan({(INVOICE, "core.a", "write"): 1})
    head = scan({(INVOICE, "core.a", use): count for use, count in head_lines.items()}, head_envelope)
    result = AttributionCheck(head_base, head_base, head, Renames({})).run()
    assert not result.failed
    assert [(g.key[1], g.before, g.after) for g in result.rule_growth] == rule_growth
    assert [(g.key[1], g.before, g.after) for g in result.shrink] == shrink
    assert result.shrink_causes == causes


@pytest.mark.parametrize(
    ("head_lines", "head_envelope", "code", "policy_allowed"),
    [
        # the change's own policy change drops the new line: listed for review, passes
        ({}, Envelope(policy="new"), 0, 1),
        # the head policy still finds it: code growth
        ({"core.b": 1}, Envelope(policy="new"), 1, 0),
        # a new engine as well could hide growth (a pin bump): code growth
        ({}, Envelope(engine="new", policy="new"), 1, 0),
        # the same policy: code growth, whatever the head scan holds
        ({}, Envelope(), 1, 0),
    ],
)
def test_growth_the_changes_own_policy_change_drops_passes_for_review(
    head_lines: dict[str, int], head_envelope: Envelope, code: int, policy_allowed: int
) -> None:
    base = scan({(INVOICE, "core.a", "write"): 1})
    head_base = scan({(INVOICE, "core.a", "write"): 1, (INVOICE, "core.b", "write"): 1})
    head_scan = scan(
        {(INVOICE, "core.a", "write"): 1, **{(INVOICE, module, "write"): n for module, n in head_lines.items()}},
        head_envelope,
    )
    result = AttributionCheck(base, head_base, head_scan, Renames({})).run()
    assert (len(result.code_growth), len(result.policy_allowed)) == (code, policy_allowed)


def test_review_rows_report_the_base_debt_and_the_head_debt() -> None:
    """A policy change allows `core.b`: head_base (head code, base policy) holds 1 more, the head
    (head code, head policy) none. The key (rule target, edge kind) holds `core.a` too, so the row
    says what the base and the head report, 1 -> 1, never the head_base stage 1 -> 2 (PR #41
    review round 1, item 6). The shrink row the same: 1 at the base, 1 at the head, not 2 -> 1."""
    base = scan({(INVOICE, "core.a", "write"): 1})
    head_base = scan({(INVOICE, "core.a", "write"): 1, (INVOICE, "core.b", "write"): 1})
    head = scan({(INVOICE, "core.a", "write"): 1}, Envelope(policy="new"))
    rows = CompareReport(growth=AttributionCheck(base, head_base, head, Renames({})).run()).review_rows()
    assert [(row["why"], row["from"], row["to"]) for row in rows] == [("policy", 1, 1), ("shrink", 1, 1)]


CYCLE = "no-new-package-cycles"
OLD_PAIR = ("alerts", "billing")
NEW_CYCLE = [("billing", "crm"), ("crm", "billing")]
RELABELLED_CYCLE = [("billing", "sales"), ("sales", "billing")]


def pair_scan(pairs: list[tuple[str, str]], envelope: Envelope | None = None) -> ScanSummary:
    """A cycle rule whose identity is the package pair, as the policy's package labels name it."""
    return ScanSummary(
        envelope=envelope or Envelope(),
        schema=1,
        lines={(CYCLE, pair): 1 for pair in pairs},
        growth={CYCLE: (0, 1)},
    )


@pytest.mark.parametrize(
    ("head_pairs", "code", "policy_allowed"),
    [
        ([OLD_PAIR], 0, 2),
        ([OLD_PAIR, *RELABELLED_CYCLE], 2, 0),
        # one dropped old row cannot pay for both grown keys
        (RELABELLED_CYCLE, 2, 0),
    ],
    ids=["the head policy drops the new cycle", "a relabel keeps it", "a relabel and one old row dropped"],
)
def test_growth_a_head_policy_that_only_relabels_still_fails(
    head_pairs: list[tuple[str, str]], code: int, policy_allowed: int
) -> None:
    head_base = pair_scan([OLD_PAIR, *NEW_CYCLE])
    head = pair_scan(head_pairs, Envelope(policy="new"))
    result = AttributionCheck(pair_scan([OLD_PAIR]), head_base, head, Renames({})).run()
    assert (len(result.code_growth), len(result.policy_allowed)) == (code, policy_allowed)


def test_compare_pairs_swaps_and_labels_policy_changes() -> None:
    base_ledger = LedgerFile(lines={(RULE, (INVOICE, "core.a", "write")): 1}, exists=True)
    head_ledger = LedgerFile(lines={(RULE, (INVOICE, "core.b", "write")): 1}, exists=True)
    base = scan({(INVOICE, "core.a", "write"): 1})
    head = scan({(INVOICE, "core.b", "write"): 1})
    relaxed = scan({})
    scans = Scans(head=head, base_head=relaxed, base=base, head_base=head)
    base_policy = RawPolicy({"rules": {RULE: {"primitive": "use-shape"}}}, [])
    head_policy = RawPolicy(
        {"rules": {RULE: {"primitive": "use-shape", "allow_shapes": ["write"]}}},
        [{"rule": RULE, "reason": "x"}],
    )
    report = Comparer(scans, base_ledger, head_ledger, base_policy, head_policy, {"core.b"}, Renames({})).report()
    assert [(s.removed[1][1], s.added[1][1]) for s in report.swaps] == [("core.a", "core.b")]
    assert report.ledger_added == []
    assert report.ledger_removed == []
    labels = {change.entry.split(" ")[0]: change.label for change in report.policy}
    assert labels == {"exception": "relax", f"rules.{RULE}": "relax"}
    assert [key for key, _ in report.touched_debt] == [(RULE, (INVOICE, "core.b", "write"))]


ONE = (INVOICE, "core.a", "write")
TWO = (INVOICE, "core.b", "write")


@pytest.mark.parametrize(
    "loosened",
    [{"report": "advisory"}, {"report": "advisory", "ledger": False}, {"replace": True, "report": "advisory"}],
)
def test_a_rule_whose_findings_stop_blocking_relaxes(loosened: dict) -> None:
    """A rule's `report`, `ledger` or `replace` that keeps its findings but stops them blocking
    removes them from what blocks: relax, not neutral."""
    held = scan({ONE: 1, TWO: 1})
    loose = scan({ONE: 1, TWO: 1})
    loose.advisory = frozenset({RULE})
    loose.lines = {}
    scans = Scans(head=loose, base_head=loose, base=held, head_base=held)
    ledger = LedgerFile(lines={}, exists=True)
    base_policy = RawPolicy({"rules": {RULE: {"primitive": "use-shape"}}}, [])
    head_policy = RawPolicy({"rules": {RULE: {"primitive": "use-shape", **loosened}}}, [])
    report = Comparer(scans, ledger, ledger, base_policy, head_policy, set(), Renames({})).report()
    assert {change.entry: (change.label, change.why) for change in report.policy} == {
        f"rules.{RULE}": ("relax", "2 findings disappear")
    }


@pytest.mark.parametrize(
    ("base", "base_head", "head_base", "head", "why"),
    [
        # only the policy changes: the same two findings appear on base code and on head code
        ({}, {ONE: 1, TWO: 1}, {}, {ONE: 1, TWO: 1}, "2 findings appear"),
        # the code changes too: ONE appears on both snapshots, TWO on head code only
        ({}, {ONE: 1}, {}, {ONE: 1, TWO: 1}, "2 findings appear"),
        ({ONE: 1, TWO: 1}, {}, {ONE: 1, TWO: 1}, {}, "2 findings disappear"),
    ],
)
def test_a_policy_entry_counts_each_finding_once_over_both_snapshots(
    base: dict, base_head: dict, head_base: dict, head: dict, why: str
) -> None:
    scans = Scans(head=scan(head), base_head=scan(base_head), base=scan(base), head_base=scan(head_base))
    ledger = LedgerFile(lines={}, exists=True)
    base_policy = RawPolicy({"rules": {RULE: {"primitive": "use-shape"}}}, [])
    head_policy = RawPolicy(
        {"rules": {RULE: {"primitive": "use-shape", "allow_shapes": ["read"]}}, "shapes": {"toolkit": {}}}, []
    )
    report = Comparer(scans, ledger, ledger, base_policy, head_policy, set(), Renames({})).report()
    assert {change.entry: change.why for change in report.policy} == {f"rules.{RULE}": why, "shapes.toolkit": why}


def has_extractor() -> bool:
    try:
        find_binary()
    except FileNotFoundError:
        return False
    return shutil.which("git") is not None


# With HOGLINT_REQUIRE_NATIVE=1 a test that needs the binary runs, and fails without it.
needs_extractor = pytest.mark.skipif(
    not has_extractor() and not native_required(), reason="needs the hoglint-facts binary"
)


CONFIG = """
schema = 1

[discovery]
first_party = ["products", "core"]

[fields]
package = { type = "id", required_on = ["products/**", "core/**"] }
tier = { type = "enum", values = ["core", "product"], required_on = ["products/**", "core/**"] }

[[assign]]
match = "products/{product}/**"
set = { package = "{product}", tier = "product" }

[[assign]]
match = "core/**"
set = { package = "core", tier = "core" }

[shapes.contract]
data = ["frozen-dataclass"]

[exports.facade]
within = "products/{product}"
paths = ["facade.py"]
shape = "contract"

[rules.public-surface]
primitive = "entrypoint"
kinds = ["import"]
select = "src.package != dst.package and dst.tier == 'product'"
identity = "module-symbol"
growth_key = ["dst.symbol"]
"""

# The producer failure the Django pack gives in an environment without Django.
FAILED_PRODUCER = "producer django.models@1 failed: NoModels: no first-party model found"

FILES = {
    "hoglint.toml": CONFIG,
    "products/__init__.py": "",
    "products/billing/__init__.py": "",
    "products/billing/logic.py": "def charge():\n    return 1\n",
    "products/billing/facade.py": "from products.billing.logic import charge\n",
    "products/billing/util.py": "from products.billing.logic import charge\n",
    "products/alerts/__init__.py": "",
    "products/alerts/logic.py": "from products.billing.logic import charge\n",
    "core/__init__.py": "",
    "core/api.py": "from products.billing.facade import charge\n",
}


def hoglint(
    repo: Path, *args: str, package_root: Path | None = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Runs the hoglint package under `package_root` on `repo`, from outside both so the working
    directory never shadows that package, with a cache of its own so tests never touch the user's."""
    root = package_root or Path(__file__).resolve().parents[2]
    cache = repo.parent / f"{repo.name}-cache"
    full_env = {**os.environ, "PYTHONPATH": str(root), "XDG_CACHE_HOME": str(cache), **(env or {})}
    command = [sys.executable, "-m", "hoglint", "--repo", str(repo), *args]
    return subprocess.run(command, capture_output=True, text=True, env=full_env, cwd=repo.parent, check=False)


def write_files(root: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(textwrap.dedent(content))


def git_in(repo: Path, *args: str) -> str:
    command = ["git", "-C", str(repo), "-c", "commit.gpgsign=false", "-c", "user.name=t", "-c", "user.email=t@t"]
    return subprocess.run([*command, *args], check=True, capture_output=True, text=True).stdout


@needs_extractor
def test_cli_check_write_ledger_and_compare_on_a_real_repo(tmp_path: Path) -> None:
    for name, content in FILES.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(textwrap.dedent(content))

    git_in(tmp_path, "init", "-q")
    assert hoglint(tmp_path, "check").returncode == 1
    assert hoglint(tmp_path, "check", "--write-ledger", "--record-growth").returncode == 0
    git_in(tmp_path, "add", "-A")
    git_in(tmp_path, "commit", "-qm", "base")
    git_in(tmp_path, "branch", "base")

    git_in(tmp_path, "mv", "products/billing/util.py", "products/alerts/util.py")
    assert hoglint(tmp_path, "check", "--write-ledger", "--record-growth").returncode == 0
    git_in(tmp_path, "add", "-A")
    moved = hoglint(tmp_path, "compare", "--base", "base")
    assert moved.returncode == 0, moved.stdout + moved.stderr
    assert "admitted moves (review) (1)" in moved.stdout

    (tmp_path / "core" / "api.py").write_text("from products.billing.logic import charge\n")
    assert hoglint(tmp_path, "check", "--write-ledger", "--record-growth").returncode == 0
    grown = hoglint(tmp_path, "compare", "--base", "base")
    assert grown.returncode == 1
    assert "code growth (fails) (1)" in grown.stdout


@needs_extractor
def test_compare_head_judges_the_commit_not_the_working_tree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    write_files(repo, FILES)
    git_in(repo, "init", "-q")
    assert hoglint(repo, "check", "--write-ledger", "--record-growth").returncode == 0
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    git_in(repo, "branch", "base")
    git_in(repo, "checkout", "-qb", "work")
    (repo / "products/billing/logic.py").write_text("def charge():\n    return 2\n")
    git_in(repo, "commit", "-qam", "clean")
    # An unstaged import and an untracked file in the working tree do not change the verdict on the
    # commit: plain compare reads them and blocks, `--head` reads the commit and passes.
    (repo / "core/api.py").write_text("from products.billing.logic import charge\n")
    (repo / "core/extra.py").write_text("from products.billing.logic import charge\n")
    assert hoglint(repo, "compare", "--base", "base").returncode == 1
    pushed = hoglint(repo, "compare", "--base", "base", "--head", "work")
    assert pushed.returncode == 0, pushed.stdout + pushed.stderr
    assert "hoglint compare: the change passes." in pushed.stdout
    # A committed violation blocks, though the working tree no longer has it.
    git_in(repo, "add", "core/api.py")
    git_in(repo, "commit", "-qm", "violation")
    (repo / "core/api.py").write_text("from products.billing.facade import charge\n")
    blocked = hoglint(repo, "compare", "--base", "base", "--head", "work")
    assert blocked.returncode == 1, blocked.stdout + blocked.stderr
    assert "code growth (fails)" in blocked.stdout
    assert "hoglint compare --base base --head work" in blocked.stdout
    missing = hoglint(repo, "compare", "--base", "base", "--head", "nowhere")
    assert missing.returncode == 3, missing.stdout + missing.stderr
    assert "--head nowhere: not a commit" in missing.stderr


@needs_extractor
def test_the_ledger_shrinks_freely_and_grows_only_with_a_person(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    # Growth per product (D67), so a use that leaves alerts does not pay for a new one in core.
    config = CONFIG.replace('growth_key = ["dst.symbol"]', 'growth_key = ["dst.symbol", "src.package"]')
    write_files(repo, {**FILES, "hoglint.toml": config})
    git_in(repo, "init", "-q")
    assert hoglint(repo, "check", "--write-ledger").returncode == 1
    assert not (repo / "hoglint.ledger").exists()
    assert hoglint(repo, "check", "--write-ledger", "--record-growth").returncode == 0
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    ledger = (repo / "hoglint.ledger").read_text()

    # A fix and a new finding in one change: the shrink takes the fixed line and adds nothing.
    (repo / "products/alerts/logic.py").write_text("from products.billing.facade import charge\n")
    (repo / "core/api.py").write_text("from products.billing.logic import charge\n")
    shrunk = hoglint(repo, "ledger", "shrink")
    assert shrunk.returncode == 0, shrunk.stdout + shrunk.stderr
    assert "removed or lowered 1 line" in shrunk.stdout, shrunk.stdout + shrunk.stderr
    lines = (repo / "hoglint.ledger").read_text().splitlines()
    assert lines == [line for line in ledger.splitlines() if "alerts.logic" not in line] != ledger.splitlines()
    assert hoglint(repo, "check").returncode == 1

    # Recording the new line needs the switch, and the hook still blocks it with HEAD's policy.
    refused = hoglint(repo, "check", "--write-ledger")
    assert refused.returncode == 1
    assert "not written: the scan adds 1 lines" in refused.stdout
    assert (repo / "hoglint.ledger").read_text().splitlines() == lines
    assert hoglint(repo, "check", "--write-ledger", "--record-growth").returncode == 0
    git_in(repo, "add", "-A")
    hook = hoglint(repo, "check", "--index")
    assert hook.returncode == 1
    assert "This change adds 1 line to hoglint.ledger, with no policy change." in hook.stdout

    # A policy change in the same commit moves lines by design: compare judges them, not the hook.
    (repo / "hoglint.toml").write_text(config + 'doc = "changed"\n')
    assert hoglint(repo, "check", "--write-ledger").returncode == 0
    git_in(repo, "add", "-A")
    assert hoglint(repo, "check", "--index").returncode == 0


EXCEPTION = """schema = 1

[[exception]]
rule = "public-surface"
match = {{ "dst.symbol" = "products.billing.logic.charge", "src.module" = "core.api" }}
reason = "core reads the charge until the facade has it"
owners = ["team-billing"]
scope = "prod"
{review_by}"""


@needs_extractor
@pytest.mark.parametrize(
    ("review_by", "hook", "ci", "says"),
    [
        ("", 1, 1, "missing review_by"),
        ('review_by = "2027-03-01"\n', 0, 0, "code growth a new exception allows (needs a person's review) (1)"),
    ],
    ids=["no review date", "complete"],
)
def test_growth_a_complete_new_exception_allows_passes_compare_for_review(
    tmp_path: Path, review_by: str, hook: int, ci: int, says: str
) -> None:
    repo = tmp_path / "repo"
    write_files(repo, FILES)
    git_in(repo, "init", "-q")
    assert hoglint(repo, "check", "--write-ledger", "--record-growth").returncode == 0
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    git_in(repo, "branch", "base")
    (repo / "core/api.py").write_text("from products.billing.logic import charge\n")
    (repo / "hoglint.exceptions.toml").write_text(EXCEPTION.format(review_by=review_by))
    git_in(repo, "add", "-A")
    checked = hoglint(repo, "check", "--index")
    assert checked.returncode == hook, checked.stdout + checked.stderr
    git_in(repo, "commit", "-qm", "head")
    compared = hoglint(repo, "compare", "--base", "base")
    assert compared.returncode == ci, compared.stdout + compared.stderr
    assert says in compared.stdout
    assert "code growth (fails)" not in compared.stdout or ci == 1


# Dev tooling the policy marks as test code is out of the rule; growth per product, so a relax in
# one product never covers growth in another.
TESTCODE_CONFIG = CONFIG.replace("\n[[assign]]", '\ntestcode = { type = "bool" }\n\n[[assign]]', 1).replace(
    "select = \"src.package != dst.package and dst.tier == 'product'\"\n"
    'identity = "module-symbol"\n'
    'growth_key = ["dst.symbol"]',
    "select = \"src.package != dst.package and dst.tier == 'product' and src.testcode != true\"\n"
    'identity = "module-symbol"\n'
    'growth_key = ["dst.symbol", "src.package"]',
)


@needs_extractor
@pytest.mark.parametrize(
    ("assign", "code", "says"),
    [
        ("core/api.py", 0, "code growth the change's own policy change allows (needs a person's review) (1)"),
        ("", 1, "code growth (fails) (1)"),
        ("products/alerts/logic.py", 1, "code growth (fails) (1)"),
    ],
    ids=["the change marks the new import's file as test code", "no policy change", "an unrelated relax"],
)
def test_growth_the_changes_own_policy_change_allows_passes_compare_for_review(
    tmp_path: Path, assign: str, code: int, says: str
) -> None:
    assert TESTCODE_CONFIG.count("src.testcode != true") == 1
    repo = tmp_path / "repo"
    write_files(repo, {**FILES, "hoglint.toml": TESTCODE_CONFIG})
    git_in(repo, "init", "-q")
    assert hoglint(repo, "check", "--write-ledger", "--record-growth").returncode == 0
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    git_in(repo, "branch", "base")
    (repo / "core/api.py").write_text("from products.billing.logic import charge\n")
    if assign:
        config = TESTCODE_CONFIG + f'\n[[assign]]\nmatch = "{assign}"\nset = {{ testcode = true }}\n'
        (repo / "hoglint.toml").write_text(config)
    assert hoglint(repo, "check", "--write-ledger", "--record-growth").returncode == 0
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "head")
    compared = hoglint(repo, "compare", "--base", "base")
    assert compared.returncode == code, compared.stdout + compared.stderr
    assert says in compared.stdout
    if assign:
        assert "relax" in compared.stdout


@needs_extractor
def test_compare_blocks_a_config_name_the_change_made_stale(tmp_path: Path) -> None:
    seeded = CONFIG + '[fields.seed]\ntype = "bool"\n\n[[assign]]\nmatch = "core/api.py"\nset = { seed = true }\n'
    repo = tmp_path / "repo"
    write_files(repo, {**FILES, "hoglint.toml": seeded})
    git_in(repo, "init", "-q")
    assert hoglint(repo, "check", "--write-ledger", "--record-growth").returncode == 0
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    git_in(repo, "branch", "base")
    git_in(repo, "mv", "core/api.py", "core/views.py")
    git_in(repo, "commit", "-qm", "move the seeded file")
    compared = hoglint(repo, "compare", "--base", "base")
    assert compared.returncode == 2, compared.stdout + compared.stderr
    introduced = compared.stdout.split("incomplete, introduced (blocks)")[1].split("\n\n")[0]
    assert "config:stale-name: core/api.py is named by [[assign]] core/api.py" in introduced


ENGINE_PACKAGE = "tools/hoglint/hoglint"
FAKE_CRATE = {
    "tools/hoglint/Cargo.toml": "[package]\nname = 'fake'\n",
    "tools/hoglint/src/main.rs": "fn main() {}\n",
    "tools/hoglint/engine-sources.txt": "[facts]\nsrc/**/*.rs\n[native]\n[engine]\nprotocol 1\nhoglint/**/*.py\n",
}


PREDATES = "note: the base commit predates hoglint, so it was not scanned."
UNPINNED = (
    "base scan failed (blocks): the base has hoglint.toml but pins no hoglint in uv.lock, so its engine is "
    "unknown. Pin hoglint there, or pass --base-engine current to scan the base with this engine."
)
UNSCANNED = (
    "base engine could not run (not judged): the base pins hoglint 0.1.0 in uv.lock, but this hoglint is a source checkout "
    "at tools/hoglint/hoglint in the repo, and the base holds no engine there. Run hoglint from an installed "
    "engine outside the repo, as CI does, or pass --base-engine current to scan the base with this engine."
)


@needs_extractor
@pytest.mark.parametrize(
    ("base_engine", "code", "says", "reason"),
    [
        # the base commit has no config: nothing to attribute against, the growth check is
        # skipped, with a short note
        ("absent", 0, "growth check skipped: the base commit predates hoglint", PREDATES),
        # the base has a config but no engine and pins none: its engine is unknown, never a skip
        ("unpinned", 2, "growth check skipped: the base engine could not run", UNPINNED),
        # the base pins an engine this source checkout cannot find there: a base engine that
        # cannot run, so compare did not judge the change
        ("pinned", 3, "growth check skipped: the base engine could not run", UNSCANNED),
        # the base engine exists but cannot run: not judged, never a skip
        ("broken", 3, "base engine could not run (not judged): the base engine failed", ""),
    ],
)
def test_compare_tells_a_base_without_engine_from_a_base_engine_that_fails(
    tmp_path: Path, base_engine: str, code: int, says: str, reason: str
) -> None:
    repo = tmp_path / "repo"
    write_files(repo, {**FILES, "hoglint.toml": CONFIG.replace("[fields]", 'exclude = ["tools/**"]\n\n[fields]')})
    crate = Path(__file__).resolve().parents[2]
    env = {}
    if base_engine == "pinned":
        write_files(repo, {"uv.lock": 'version = 1\n\n[[package]]\nname = "hoglint"\nversion = "0.1.0"\n'})
    if base_engine == "broken":
        shutil.copytree(crate / "hoglint", repo / ENGINE_PACKAGE, ignore=shutil.ignore_patterns("__pycache__"))
        (repo / ENGINE_PACKAGE / "__main__.py").write_text("raise SystemExit('broken base engine')\n")
        write_files(repo, FAKE_CRATE)
        fake_binary = tmp_path / "base-facts"
        base_sources = EngineSources.read(repo / "tools/hoglint")
        assert base_sources is not None
        fake_binary.write_text(f"#!/bin/sh\necho {base_sources.digest(NATIVE)}\n")
        fake_binary.chmod(0o755)
        env["HOGLINT_BASE_FACTS_BIN"] = str(fake_binary)
    if base_engine == "absent":
        config = (repo / "hoglint.toml").read_text()
        (repo / "hoglint.toml").unlink()
    git_in(repo, "init", "-q")
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    git_in(repo, "branch", "base")
    if base_engine == "absent":
        (repo / "hoglint.toml").write_text(config)

    # The head engine is a source checkout inside the repo: its crate sits next to its package.
    shutil.rmtree(repo / "tools", ignore_errors=True)
    head_engine = repo / "tools/hoglint"
    shutil.copytree(crate, head_engine, ignore=shutil.ignore_patterns("__pycache__", "target", ".*"))
    assert hoglint(repo, "check", "--write-ledger", "--record-growth", package_root=head_engine).returncode == 0
    git_in(repo, "add", "-A")
    compared = hoglint(repo, "compare", "--base", "base", package_root=head_engine, env=env)
    assert compared.returncode == code, compared.stdout + compared.stderr
    assert says in compared.stdout
    as_json = hoglint(repo, "compare", "--base", "base", "--json", package_root=head_engine, env=env)
    data = json.loads(as_json.stdout)
    assert (as_json.returncode, data["exit_code"]) == (code, code), as_json.stderr
    assert data["headline"] == compared.stdout.splitlines()[0]
    assert bool(data["base"]["failure"]) == (base_engine != "absent")
    assert data["base"]["note"] == (reason if base_engine == "absent" else "")
    assert data["verdict"] == {2: "undecided", 3: "not-judged"}.get(code, "pass")
    if base_engine in ("pinned", "unpinned"):
        assert reason in compared.stdout
        failed = "the base scan failed" if code == 2 else "was not judged: the base engine could not run"
        assert failed in compared.stdout.splitlines()[0]
        assert "predates hoglint" not in compared.stdout + compared.stderr
        return
    if base_engine == "absent":
        # Second line, under the verdict, so a CI step summary shows it; and on stderr.
        assert compared.stdout.splitlines()[1] == reason, compared.stdout
        assert reason in compared.stderr
        listed = hoglint(repo, "compare", "--base", "base", "--all", package_root=head_engine, env=env)
        assert listed.stdout.splitlines()[0] == reason, listed.stdout


@needs_extractor
def test_compare_runs_a_changed_base_engine_as_the_engine_it_was_asked_for(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    crate = Path(__file__).resolve().parents[2]
    shutil.copytree(crate, repo / "tools/hoglint", ignore=shutil.ignore_patterns("__pycache__", "target", ".*"))
    write_files(repo, {**FILES, "hoglint.toml": CONFIG.replace("[fields]", 'exclude = ["tools/**"]\n\n[fields]')})
    git_in(repo, "init", "-q")
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    git_in(repo, "branch", "base")
    views = repo / "tools/hoglint/hoglint/views.py"
    views.write_text(views.read_text() + "\n# an engine edit\n")
    git_in(repo, "commit", "-qam", "engine edit")
    compared = hoglint(repo, "--engine", "native", "compare", "--base", "base", package_root=repo / "tools/hoglint")
    assert "so the full base scan ran" in compared.stdout, compared.stdout + compared.stderr
    assert "base scan failed" not in compared.stdout


LOADER = {
    "core/loader.py": "def load(name):\n    return name\n",
    "core/boot.py": "from core.loader import load\n\nload('jobs')\nload('tasks')\n",
}
REGISTRY = (
    '\n[registries.jobs]\nloader = "core.loader.load"\nmodule = "products/{product}/jobs.py"\nattribute = "JOBS"\n'
)
TASKS_CALL = "config:undeclared-registry: core/boot.py:4 calls core.loader.load('tasks')"
SIGNALS_CALL = "config:undeclared-registry: core/more.py:3 calls core.loader.load('signals')"


@needs_extractor
@pytest.mark.parametrize(
    ("change", "says"),
    [
        # a registry the policy declares makes the reading check old calls of its loader; a call
        # the change adds stays introduced
        (
            "policy",
            [
                "the change cannot be decided: 1 new unknowns; 1 old unknowns the policy change exposes.",
                f"incomplete, introduced (blocks) (1)\n  {SIGNALS_CALL}",
                f"incomplete, exposed by the policy change in code the base already had (blocks) (1)\n  {TASKS_CALL}",
            ],
        ),
        # an engine that starts to read registry calls, under the same policy
        (
            "engine",
            [
                "the change cannot be decided: 1 old unknowns the scanner change exposes.",
                f"incomplete, exposed by the scanner change in code the base already had (blocks) (1)\n  {TASKS_CALL}",
            ],
        ),
    ],
)
def test_compare_tells_unknowns_a_policy_or_engine_change_exposes_in_base_code(
    tmp_path: Path, change: str, says: list[str]
) -> None:
    repo = tmp_path / "repo"
    config = CONFIG
    head_engine = repo / "tools/hoglint"
    engine = head_engine / "hoglint/rules/engine.py"
    reads = ""
    if change == "engine":
        crate = Path(__file__).resolve().parents[2]
        shutil.copytree(crate, head_engine, ignore=shutil.ignore_patterns("__pycache__", "target", ".*"))
        config = CONFIG.replace("[fields]", 'exclude = ["tools/**"]\n\n[fields]') + REGISTRY
        reads = engine.read_text()
        engine.write_text(reads.replace("        if registry_calls:\n", "        if registry_calls and False:\n"))
    write_files(repo, {**FILES, **LOADER, "hoglint.toml": config})
    git_in(repo, "init", "-q")
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    git_in(repo, "branch", "base")
    if change == "engine":
        engine.write_text(reads)
    else:
        (repo / "hoglint.toml").write_text(config + REGISTRY)
        (repo / "core/more.py").write_text("from core.loader import load\n\nload('signals')\n")
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "head")
    if change == "engine":
        compared = hoglint(repo, "--engine", "native", "compare", "--base", "base", package_root=head_engine)
    else:
        compared = hoglint(repo, "compare", "--base", "base")
    assert compared.returncode == 2, compared.stdout + compared.stderr
    for text in says:
        assert text in compared.stdout, compared.stdout


@pytest.mark.parametrize(
    ("lock", "error"),
    [
        (None, ""),
        # a lock the pin cannot be read from leaves the base engine unknown, never absent
        ("[[package]\n", "does not read"),
        (
            '[[package]]\nname = "hoglint"\nversion = "0.3.0"\n[[package]]\nname = "hoglint"\nversion = "0.4.0"\n',
            "pins",
        ),
    ],
    ids=["no lock", "broken lock", "two versions"],
)
def test_a_lock_without_one_readable_pin_is_unknown_unless_it_is_absent(
    tmp_path: Path, lock: str | None, error: str
) -> None:
    if lock is not None:
        (tmp_path / "uv.lock").write_text(lock)
    if not error:
        assert LockPin.read(tmp_path / "uv.lock") is None
        return
    with pytest.raises(EngineError, match=error):
        LockPin.read(tmp_path / "uv.lock")


RUNNING_VERSION = "0.2.0"
# The `hoglint/__main__.py` of a pinned engine the stub installs: it records what compare asks of
# the engine, which of this engine's locators reached it (its own directory on PYTHONPATH is not
# one) and which interpreter runs it, then runs the engine package it sits in.
PINNED_MAIN = """\
import os
import sys
import json
from pathlib import Path

here = Path(__file__).resolve().parents[1]
inherited = sorted(name for name in {locators!r} if name in os.environ and Path(os.environ[name]).resolve() != here)
with open({log!r}, "a") as handle:
    handle.write(json.dumps([*sys.argv[1:], inherited, sys.executable]) + "\\n")
if {silent!r} and "scan" in sys.argv:
    sys.exit(0)
from hoglint.cli import entry

sys.exit(entry())
"""
# Run by the install template with the version and the target: it installs this engine as that
# version, with its native module and an extractor that reports another build id, and logs it.
STUB_INSTALL = """\
import sys
import json
import shutil
from pathlib import Path

version, target = sys.argv[1], Path(sys.argv[2])
with open({log!r}, "a") as handle:
    handle.write(json.dumps(["install", version]) + "\\n")
shutil.copytree(Path({site!r}) / "hoglint", target / "hoglint")
shutil.copytree(Path({native!r}) / "hoglint_native", target / "hoglint_native")
(target / "hoglint" / "__main__.py").write_text({main!r})
binary = target / "hoglint" / "bin" / "hoglint-facts"
binary.parent.mkdir()
shutil.copy({binary!r}, binary)
info = target / f"hoglint-{{version}}.dist-info"
info.mkdir()
(info / "METADATA").write_text(f"Metadata-Version: 2.1\\nName: hoglint\\nVersion: {{version}}\\n")
(info / "RECORD").write_text(f"hoglint/bin/hoglint-facts,,{{binary.stat().st_size}}\\n")
"""
# Added to STUB_INSTALL for an install with dependencies, as the default template makes one: the
# files of this engine's dependency distributions, `.pth` files too, copied into the target.
STUB_DEPENDENCIES = """
import importlib.metadata
for name in {dependencies!r}:
    for file in importlib.metadata.distribution(name).files or ():
        source = Path(file.locate())
        if ".." not in file.parts and source.is_file():
            (target / file).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(source, target / file)
"""
# The distributions an installed engine needs beside its own (pyproject.toml's dependencies).
ENGINE_DEPENDENCIES = ("meteorjson", "meteorjson-orjson", "pyyaml")


def installed_engine(root: Path) -> Path:
    """The engine package as a wheel installs it: no crate next to it, and the distribution's
    metadata. Returns the directory that holds both."""
    site = root / "site"
    package = Path(__file__).resolve().parents[2] / "hoglint"
    shutil.copytree(package, site / "hoglint", ignore=shutil.ignore_patterns("__pycache__"))
    info = site / f"hoglint-{RUNNING_VERSION}.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: hoglint\nVersion: {RUNNING_VERSION}\n")
    return site


def stub_install(root: Path, site: Path, silent: bool, main: str | None = None, with_dependencies: bool = False) -> str:
    """An install template for `[engine] install`, and the stub it runs; both log to root/engine.log.
    `main` replaces the installed engine's `__main__.py` (`PINNED_MAIN`); `with_dependencies`
    installs the engine's dependencies next to it."""
    pinned_binary = root / "pinned-facts"
    pinned_binary.write_text(
        f'#!/bin/sh\n[ "$1" = "--build-id" ] && echo pinned-build && exit 0\nexec {find_binary()} "$@"\n'
    )
    pinned_binary.chmod(0o755)
    log, native = str(root / "engine.log"), str(bridge.built_module_dir())
    main = main or PINNED_MAIN.format(log=log, silent=silent, locators=ENGINE_LOCATORS)
    stub = root / "install.py"
    code = STUB_INSTALL.format(log=log, site=str(site), native=native, main=main, binary=str(pinned_binary))
    if with_dependencies:
        code += STUB_DEPENDENCIES.format(dependencies=ENGINE_DEPENDENCIES)
    stub.write_text(code)
    return f"{shlex.quote(sys.executable)} {shlex.quote(str(stub))} {{version}} {{target}}"


def lock_pinning(version: str | None) -> str:
    """A uv.lock that pins hoglint at `version`, or pins no hoglint."""
    if version is None:
        return "version = 1\n"
    return f'version = 1\n\n[[package]]\nname = "hoglint"\nversion = "{version}"\n'


def engine_calls(log: Path) -> list[list[str]]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def test_compare_installs_the_pinned_engine_and_runs_it_under_this_interpreter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ENGINE_LOCATORS:
        monkeypatch.setenv(name, str(tmp_path / "this-engine"))
    target = tmp_path / "a cache" / "engines" / "0.1.0"
    # the target path holds a space, and stays one word
    installs = [
        "uv",
        "pip",
        "install",
        "--python",
        sys.executable,
        "--target",
        str(target),
        "hoglint==0.1.0",
    ]
    assert EngineInstalls.command(DEFAULT_INSTALL, "0.1.0", target) == installs
    engine = BaseEngines.installed_engine(target)
    assert engine.command == (sys.executable, "-c", RUN_INSTALLED, str(target))
    assert {name: engine.env.get(name) for name in ENGINE_LOCATORS} == {
        name: str(target) if name == "PYTHONPATH" else None for name in ENGINE_LOCATORS
    }


@needs_extractor
@pytest.mark.parametrize(
    ("pin", "silent", "in_repo", "code", "says", "asked"),
    [
        # the base pins the running version: this process scans it, nothing is installed
        (RUNNING_VERSION, False, False, 1, "code growth (fails) (1)", []),
        # another version: it is installed, gives its id, then scans base and head
        ("0.1.0", False, False, 1, "code growth (fails) (1)", ["install", "engine-id", "scan", "scan"]),
        # an engine installed in a virtual environment inside the checkout is still an installed
        # engine: it runs the version the base pins, as CI does, never looks for itself in the base
        ("0.1.0", False, True, 1, "code growth (fails) (1)", ["install", "engine-id", "scan", "scan"]),
        # no pin: the base's engine is unknown, so compare cannot decide
        (None, False, False, 2, UNPINNED, []),
        # an engine that prints no summary is a base engine that failed: not judged
        (
            "0.1.0",
            True,
            False,
            3,
            "base engine could not run (not judged): the base engine failed (exit 0)",
            ["install", "engine-id", "scan"],
        ),
    ],
    ids=["same version", "other version", "other version from a venv in the repo", "no pin", "no summary"],
)
def test_an_installed_engine_scans_the_base_with_the_version_the_base_pins(
    tmp_path: Path, pin: str | None, silent: bool, in_repo: bool, code: int, says: str, asked: list[str]
) -> None:
    repo = tmp_path / "repo"
    site = installed_engine(repo / ".venv" if in_repo else tmp_path)
    install = stub_install(tmp_path, site, silent)
    config = CONFIG + f"\n[engine]\ninstall = '{install}'\n"
    # The head pins the engine that runs, as after `uv sync`; the base pins `pin`.
    write_files(repo, {**FILES, ".gitignore": ".venv/\n", "uv.lock": lock_pinning(None), "hoglint.toml": config})
    git_in(repo, "init", "-q")
    assert hoglint(repo, "check", "--write-ledger", "--record-growth", package_root=site).returncode == 0
    (repo / "uv.lock").write_text(lock_pinning(pin))
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    git_in(repo, "branch", "base")
    (repo / "uv.lock").write_text(lock_pinning(RUNNING_VERSION))
    (repo / "core" / "api.py").write_text("from products.billing.logic import charge\n")
    assert hoglint(repo, "check", "--write-ledger", "--record-growth", package_root=site).returncode == 0
    git_in(repo, "commit", "-qam", "head")

    compared = hoglint(repo, "compare", "--base", "base", package_root=site)
    assert compared.returncode == code, compared.stdout + compared.stderr
    assert says in compared.stdout
    log = tmp_path / "engine.log"
    calls = engine_calls(log)
    assert ["scan" if "scan" in call else call[0] for call in calls] == asked
    # The pinned engine runs under the head's interpreter, with none of the head engine's locators.
    assert all(call == ["install", pin] or call[-2:] == [[], sys.executable] for call in calls)
    if pin is None or asked != ["install", "engine-id", "scan", "scan"]:
        return
    # The install is kept by version, and the pinned engine's summaries under its own id, so the
    # next compare installs nothing and reads them.
    again = hoglint(repo, "compare", "--base", "base", package_root=site)
    assert "base summary: the stored summary" in again.stdout, again.stdout + again.stderr
    assert engine_calls(log)[len(calls) :] == [["engine-id", [], sys.executable]]
    assert list((repo.parent / "repo-cache").rglob("native-pinned-build"))
    # A kept install that lost a file to the cache's prune is installed again, never used.
    calls = engine_calls(log)
    kept = repo.parent / "repo-cache" / "hoglint" / "engines" / f"{pin}-py{sys.version_info[0]}.{sys.version_info[1]}"
    (kept / "hoglint" / "bin" / "hoglint-facts").unlink()
    pruned = hoglint(repo, "compare", "--base", "base", package_root=site)
    assert pruned.returncode == code, pruned.stdout + pruned.stderr
    assert engine_calls(log)[len(calls) :] == [["install", pin], ["engine-id", [], sys.executable]]


OTHER_PIN = f"hoglint {RUNNING_VERSION} is installed, this tree pins 9.9.9; run `uv sync`"


@needs_extractor
@pytest.mark.parametrize("lock", ["uv.lock", "./uv.lock"])
@pytest.mark.parametrize(
    ("worktree_pin", "staged_pin", "head_pin", "codes"),
    [
        # the tree pins the engine that runs, or no hoglint: every command runs
        (RUNNING_VERSION, RUNNING_VERSION, RUNNING_VERSION, [0, 0, 0, 0]),
        (None, None, None, [0, 0, 0, 0]),
        # each command reads the pin of the tree it judges: the working tree's for `check` and
        # `compare`, the index's for `check --index`, the head commit's for `compare --head`
        ("9.9.9", RUNNING_VERSION, RUNNING_VERSION, [3, 0, 3, 0]),
        (RUNNING_VERSION, "9.9.9", "9.9.9", [0, 3, 0, 3]),
    ],
)
def test_an_installed_engine_refuses_a_tree_that_pins_another_version(
    tmp_path: Path, worktree_pin: str | None, staged_pin: str | None, head_pin: str | None, codes: list[int], lock: str
) -> None:
    repo = tmp_path / "repo"
    site = installed_engine(tmp_path)
    # `./uv.lock` names the same file as the snapshot's `uv.lock`, so every tree's pin is read.
    config = CONFIG + f"\n[engine]\nlock = '{lock}'\n"
    write_files(repo, {**FILES, "uv.lock": lock_pinning(RUNNING_VERSION), "hoglint.toml": config})
    git_in(repo, "init", "-q")
    assert hoglint(repo, "check", "--write-ledger", "--record-growth", package_root=site).returncode == 0
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    git_in(repo, "branch", "base")
    (repo / "uv.lock").write_text(lock_pinning(head_pin))
    git_in(repo, "commit", "-qam", "head", "--allow-empty")
    (repo / "uv.lock").write_text(lock_pinning(staged_pin))
    git_in(repo, "add", "uv.lock")
    (repo / "uv.lock").write_text(lock_pinning(worktree_pin))
    commands = [
        ("check",),
        ("check", "--index"),
        ("compare", "--base", "base"),
        ("compare", "--base", "base", "--head", "HEAD"),
    ]
    ran = [hoglint(repo, *command, package_root=site) for command in commands]
    assert [done.returncode for done in ran] == codes, [done.stdout + done.stderr for done in ran]
    for done, code in zip(ran, codes, strict=True):
        assert (OTHER_PIN in done.stderr) is (code == 3), done.stderr
        assert len(done.stderr.splitlines()) == (1 if code == 3 else 0), done.stderr


def test_the_base_engine_lock_behind_a_link_gives_the_pin_it_leads_to(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    lock = 'version = 1\n\n[[package]]\nname = "hoglint"\nversion = "0.1.0"\n'
    write_files(repo, {**FILES, "locks/uv.lock": lock})
    (repo / "uv.lock").symlink_to("locks/uv.lock")
    git_in(repo, "init", "-q")
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    sha = git_in(repo, "rev-parse", "HEAD").strip()
    snapshots = Snapshots(repo, tmp_path / "work")
    (tmp_path / "work").mkdir()
    base = CompareBase(snapshots, sha, snapshots.tree_of(sha))
    assert base.config is not None
    assert LockPin.read(base.policy / base.config.engine.lock) == "0.1.0"


def failed_scan(reason: str) -> ScanSummary:
    failure = IncompleteRecord(
        "public-surface", reason, reason, IncompleteCause.EXTRACTOR, (), "", IncompleteKind.PRODUCER_FAILED, "", 0
    )
    return ScanSummary(incomplete=[failure])


@pytest.mark.parametrize(
    ("head", "dropped"),
    [
        # the base engine missed something of this environment: no reference, not judged
        (ScanSummary(), True),
        # the head scan fails the same way: the base is still a reference
        (failed_scan(FAILED_PRODUCER), False),
    ],
    ids=["base only", "both"],
)
def test_a_base_scan_with_a_producer_failure_the_head_lacks_is_no_reference(head: ScanSummary, dropped: bool) -> None:
    scans = Scans(head=head, base=failed_scan(FAILED_PRODUCER))
    scans.drop_incomplete_base()
    assert (scans.base is None) is dropped
    expected = f"the base engine could not run fully in this environment: {FAILED_PRODUCER}" if dropped else ""
    assert scans.base_failure == expected
    assert scans.base_not_judged is dropped


@needs_extractor
@pytest.mark.parametrize(
    ("imported", "code", "says"),
    [
        # a summary exported by CI and imported by key replaces the base scan
        ("as exported", 1, "base summary: the stored summary {key}"),
        # without it, compare runs the base scan and says no CI summary was found
        ("none", 1, "base summary: no CI summary was found for {key}, so the full base scan ran"),
        # a CI summary with a producer failure is never imported: compare scans the base itself
        ("failed producer", 1, "base summary: no CI summary was found for {key}, so the full base scan ran"),
    ],
)
def test_compare_reads_a_ci_summary_by_its_key(tmp_path: Path, imported: str, code: int, says: str) -> None:
    repo = tmp_path / "repo"
    write_files(repo, FILES)
    git_in(repo, "init", "-q")
    assert hoglint(repo, "check", "--write-ledger", "--record-growth").returncode == 0
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    git_in(repo, "branch", "base")
    published = tmp_path / "summary.json"
    ci = {"XDG_CACHE_HOME": str(tmp_path / "ci-cache"), "CI": "true"}
    key = hoglint(repo, "summary", "export", "--file", str(published), env=ci).stdout.strip()
    assert key.startswith("hoglint-summary-p")
    assert hoglint(repo, "summary", "key", "--ref", "base", env=ci).stdout.strip() == key
    if imported == "failed producer":
        summary = ScanSummary.read(published)
        summary.incomplete.append(
            IncompleteRecord(
                "public-surface",
                FAILED_PRODUCER,
                FAILED_PRODUCER,
                IncompleteCause.EXTRACTOR,
                (),
                "",
                IncompleteKind.PRODUCER_FAILED,
                "",
                0,
            )
        )
        summary.write(published)

    (repo / "core" / "api.py").write_text("from products.billing.logic import charge\n")
    assert hoglint(repo, "check", "--write-ledger", "--record-growth").returncode == 0
    git_in(repo, "add", "-A")
    pr = {"XDG_CACHE_HOME": str(tmp_path / "pr-cache"), "CI": "true"}
    if imported != "none":
        done = hoglint(repo, "summary", "import", "--file", str(published), env=pr)
        assert done.stdout.strip() == ("" if imported == "failed producer" else key), done.stdout + done.stderr
    compared = hoglint(repo, "compare", "--base", "base", env=pr)
    assert compared.returncode == code, compared.stdout + compared.stderr
    assert says.format(key=key) in compared.stdout
    if code == 1:
        assert "code growth (fails) (1)" in compared.stdout
        return
    assert compared.stdout.startswith("hoglint compare: the change cannot be decided: the base scan failed.\n")


@needs_extractor
def test_compare_in_a_hook_never_writes_its_base_checkout_into_the_index_git_hands_the_hook(tmp_path: Path) -> None:
    """git hands its hooks GIT_INDEX_FILE. A base checkout made with it writes the base's files
    into the developer's index: a file the branch added shows as a staged deletion."""
    repo = tmp_path / "repo"
    write_files(repo, FILES)
    git_in(repo, "init", "-q")
    assert hoglint(repo, "check", "--write-ledger", "--record-growth").returncode == 0
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    git_in(repo, "branch", "base")
    linked = tmp_path / "linked"
    git_in(repo, "worktree", "add", "-qb", "work", str(linked))
    (linked / "products/billing/extra.py").write_text("def extra():\n    return 1\n")
    git_in(linked, "add", "products/billing/extra.py")
    git_in(linked, "commit", "-qm", "work")
    index = Path(git_in(linked, "rev-parse", "--path-format=absolute", "--git-path", "index").strip())
    before = index.read_bytes()
    hook_env = {"GIT_INDEX_FILE": str(index), "GIT_PREFIX": "", "GIT_DIR": str(index.parent)}
    compared = hoglint(linked, "compare", "--base", "base", "--head", "work", env=hook_env)
    assert compared.returncode == 0, compared.stdout + compared.stderr
    assert index.read_bytes() == before
    assert git_in(linked, "status", "--porcelain") == ""
    assert git_in(repo, "worktree", "list", "--porcelain").count("worktree ") == 2


@needs_extractor
def test_check_index_reads_the_index_git_hands_the_hook(tmp_path: Path) -> None:
    """`git commit -a` and a commit of named paths hand the pre-commit hook an index of their own
    in GIT_INDEX_FILE: `check --index` judges that one, not the repository's."""
    repo = tmp_path / "repo"
    write_files(repo, FILES)
    git_in(repo, "init", "-q")
    assert hoglint(repo, "check", "--write-ledger", "--record-growth").returncode == 0
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    staged = tmp_path / "hook-index"
    shutil.copyfile(repo / ".git" / "index", staged)
    (repo / "core/api.py").write_text("from products.billing.logic import charge\n")
    env = {**os.environ, "GIT_INDEX_FILE": str(staged)}
    subprocess.run(["git", "-C", str(repo), "add", "core/api.py"], check=True, env=env)
    assert hoglint(repo, "check", "--index").returncode == 0
    blocked = hoglint(repo, "check", "--index", env={"GIT_INDEX_FILE": str(staged)})
    assert blocked.returncode == 1, blocked.stdout + blocked.stderr


def branched_repo(repo: Path, files: dict[str, str]) -> None:
    """A repo with a ledger, a `base` branch and a `work` branch one commit ahead of it."""
    write_files(repo, files)
    git_in(repo, "init", "-q")
    assert hoglint(repo, "check", "--write-ledger", "--record-growth").returncode == 0
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    git_in(repo, "branch", "base")
    git_in(repo, "checkout", "-qb", "work")
    (repo / "products/billing/extra.py").write_text("def extra():\n    return 1\n")
    git_in(repo, "add", "products/billing/extra.py")
    git_in(repo, "commit", "-qm", "work")


def terminated_at(marker: Path, command: list[str], env: dict[str, str], cwd: Path) -> tuple[int, str]:
    """Runs `command`, sends it TERM once `marker` exists, and returns its exit code and stderr."""
    run = subprocess.Popen(command, env=env, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        for _ in range(600):
            if marker.exists() or run.poll() is not None:
                break
            time.sleep(0.1)
        assert marker.exists(), run.communicate()
        run.send_signal(signal.SIGTERM)
        _, stderr = run.communicate(timeout=60)
    finally:
        run.kill()
    return run.returncode, stderr


def compare_env(
    tmp_path: Path, temp: Path, path: str | None = None, package_root: Path | None = None
) -> dict[str, str]:
    return {
        **os.environ,
        "PYTHONPATH": str(package_root or Path(__file__).resolve().parents[2]),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "PATH": path or os.environ["PATH"],
        "TMPDIR": str(temp),
    }


COMPARE = ["compare", "--base", "base", "--head", "work"]


@needs_extractor
@pytest.mark.parametrize("hooks_path", [False, True])
def test_a_base_checkout_runs_no_git_hook(tmp_path: Path, hooks_path: bool) -> None:
    """git runs `post-checkout` in a checkout `git worktree add` makes; in a monorepo that hook
    installs packages into a checkout the run deletes a moment later. Neither the repo's own
    hooks nor the ones a `core.hooksPath` names run in a base checkout."""
    repo = tmp_path / "repo"
    branched_repo(repo, FILES)
    hooks = tmp_path / "hooks" if hooks_path else repo / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    marker = tmp_path / "hook-ran"
    (hooks / "post-checkout").write_text(f'#!/bin/sh\n: > "{marker}"\n')
    (hooks / "post-checkout").chmod(0o755)
    if hooks_path:
        git_in(repo, "config", "core.hooksPath", str(hooks))
    compared = hoglint(repo, *COMPARE)
    assert compared.returncode == 0, compared.stdout + compared.stderr
    assert not marker.exists()


@needs_extractor
def test_a_compare_stopped_by_sigterm_removes_its_base_checkout(tmp_path: Path) -> None:
    """A hook's watchdog sends TERM at its deadline. The run unwinds: the base checkout, its
    `.git/worktrees` entry and the work directory go, and it exits 3, not judged."""
    repo = tmp_path / "repo"
    branched_repo(repo, FILES)
    # A git that holds still once the base checkout exists, so the TERM lands while it does.
    tools, checked_out, temp = tmp_path / "tools", tmp_path / "checked-out", tmp_path / "tmp"
    tools.mkdir()
    temp.mkdir()
    real_git = shutil.which("git")
    assert real_git is not None
    (tools / "git").write_text(
        "#!/bin/sh\n"
        f'"{real_git}" "$@" || exit $?\n'
        f'case "$*" in *"worktree add"*) : > "{checked_out}"; exec sleep 60;; esac\n'
    )
    (tools / "git").chmod(0o755)
    env = compare_env(tmp_path, temp, f"{tools}{os.pathsep}{os.environ['PATH']}")
    command = [sys.executable, "-m", "hoglint", "--repo", str(repo), *COMPARE]
    code, stderr = terminated_at(checked_out, command, env, tmp_path)
    assert code == 3, stderr
    assert "hoglint could not run: stopped by SIGTERM." in stderr
    assert git_in(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert not list((repo / ".git" / "worktrees").glob("*"))
    assert not list(temp.iterdir())


@needs_extractor
def test_a_compare_stopped_during_its_cleanup_finishes_the_cleanup(tmp_path: Path) -> None:
    """A TERM while the run removes its base checkout waits for the removal: the checkout, its
    `.git/worktrees` entry and the work directory go, and the run still ends as stopped (exit 3)."""
    repo = tmp_path / "repo"
    branched_repo(repo, FILES)
    # A git that holds still before it removes the checkout, so the TERM lands inside the removal.
    tools, removing, temp = tmp_path / "tools", tmp_path / "removing", tmp_path / "tmp"
    tools.mkdir()
    temp.mkdir()
    real_git = shutil.which("git")
    assert real_git is not None
    script = [
        "#!/bin/sh",
        f'case "$*" in *"worktree remove"*) : > "{removing}"; sleep 2;; esac',
        f'exec "{real_git}" "$@"',
    ]
    (tools / "git").write_text("\n".join(script) + "\n")
    (tools / "git").chmod(0o755)
    env = compare_env(tmp_path, temp, f"{tools}{os.pathsep}{os.environ['PATH']}")
    command = [sys.executable, "-m", "hoglint", "--repo", str(repo), *COMPARE]
    code, stderr = terminated_at(removing, command, env, tmp_path)
    assert code == 3, stderr
    assert "hoglint could not run: stopped by SIGTERM." in stderr
    assert git_in(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert not list((repo / ".git" / "worktrees").glob("*"))
    assert not list(temp.iterdir())


@needs_extractor
def test_a_compare_stopped_during_worktree_add_removes_the_locked_checkout(tmp_path: Path) -> None:
    """A TERM while `git worktree add` fills the checkout kills git before it drops the
    worktree's `initializing` lock, and git refuses to remove a locked worktree with one
    `--force`. The run still removes the checkout and its `.git/worktrees` entry."""
    repo = tmp_path / "repo"
    # A smudge filter that holds still, so the TERM lands while git fills the checkout.
    smudging, temp = tmp_path / "smudging", tmp_path / "tmp"
    temp.mkdir()
    branched_repo(repo, {**FILES, ".gitattributes": "*.py filter=slow\n"})
    git_in(repo, "config", "filter.slow.smudge", f': > "{smudging}"; sleep 20; cat')
    command = [sys.executable, "-m", "hoglint", "--repo", str(repo), *COMPARE]
    code, stderr = terminated_at(smudging, command, compare_env(tmp_path, temp), tmp_path)
    assert code == 3, stderr
    assert "hoglint could not run: stopped by SIGTERM." in stderr
    assert git_in(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert not list((repo / ".git" / "worktrees").glob("*"))
    assert not list(temp.iterdir())


@needs_extractor
def test_compare_json_says_when_a_stored_summary_stood_in(tmp_path: Path) -> None:
    """`from_store` of `base` and `head`: false when the scan ran, true when a stored summary stood
    in, null when there is no base scan."""
    repo = tmp_path / "repo"
    write_files(repo, {"products/__init__.py": "", "products/billing/__init__.py": ""})
    git_in(repo, "init", "-q")
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "before hoglint")
    git_in(repo, "branch", "predates")
    write_files(repo, FILES)
    assert hoglint(repo, "check", "--write-ledger", "--record-growth").returncode == 0
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    git_in(repo, "branch", "base")
    git_in(repo, "checkout", "-qb", "work")
    (repo / "products/billing/extra.py").write_text("def extra():\n    return 1\n")
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "work")

    def from_store(base: str) -> tuple[bool | None, bool | None]:
        done = hoglint(repo, "compare", "--base", base, "--head", "work", "--json")
        data = json.loads(done.stdout)
        return data["base"]["from_store"], data["head"]["from_store"]

    assert from_store("base") == (False, False)
    assert from_store("base") == (True, True)
    assert from_store("predates") == (None, True)


# The `hoglint/__main__.py` of a pinned engine whose scan holds a work directory and waits: it runs
# the engine's own `main`, so a TERM unwinds it through its own handler (D212).
HOLDING_MAIN = """\
import sys
import time
import tempfile
from pathlib import Path

import hoglint.cli


def hold(args):
    with tempfile.TemporaryDirectory(prefix="hoglint-") as work:
        Path({held!r}).write_text(work)
        time.sleep(60)
    return 0


if "scan" in sys.argv:
    hoglint.cli.command = hold
sys.exit(hoglint.cli.entry())
"""


@needs_extractor
def test_a_compare_stopped_during_a_base_engine_run_lets_the_engine_clean_up(tmp_path: Path) -> None:
    """A TERM while the base engine scans in its own process reaches that process, which unwinds
    through its own handler and removes its work directory before the compare exits."""
    repo, temp, held = tmp_path / "repo", tmp_path / "tmp", tmp_path / "held"
    temp.mkdir()
    site = installed_engine(tmp_path)
    install = stub_install(tmp_path, site, silent=False, main=HOLDING_MAIN.format(held=str(held)))
    config = CONFIG + f"\n[engine]\ninstall = '{install}'\n"
    write_files(repo, {**FILES, "uv.lock": lock_pinning(None), "hoglint.toml": config})
    git_in(repo, "init", "-q")
    assert hoglint(repo, "check", "--write-ledger", "--record-growth", package_root=site).returncode == 0
    (repo / "uv.lock").write_text(lock_pinning("0.1.0"))
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "base")
    git_in(repo, "branch", "base")
    (repo / "uv.lock").write_text(lock_pinning(RUNNING_VERSION))
    git_in(repo, "commit", "-qam", "head")
    command = [sys.executable, "-m", "hoglint", "--repo", str(repo), "compare", "--base", "base"]
    env = compare_env(tmp_path, temp, package_root=site)
    code, stderr = terminated_at(held, command, env, tmp_path)
    assert code == 3, stderr
    assert "hoglint could not run: stopped by SIGTERM." in stderr
    assert not Path(held.read_text()).exists()
    assert not list(temp.iterdir())
