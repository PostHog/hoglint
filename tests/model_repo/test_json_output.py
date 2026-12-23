"""`check --json` and `compare --json` on the model repository: the contract CI reads.

Each scenario's JSON is held to a stored golden file: a clean commit, one new finding, a stale
ledger line, a config error, a large change and a moved module under `compare`, and the hook's
line scope with one finding and with debt on changed lines. The schema test holds the contract's
keys, written here and not read from the code, so a change to a key fails until the contract and
its page change with it. The drift test reads each text view next to its JSON: every section the
text prints has a counterpart in the JSON, or a reason it has none. Rewrite the golden files with
`HOGLINT_REFRESH_GENERATED=1` and read the diff."""

from __future__ import annotations

import io
import os
import re
import json
import shutil
import contextlib
import subprocess
import dataclasses
from collections.abc import Callable, Iterator
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

import pytest

from hoglint import (
    cli,
    compare as compare_module,
)
from hoglint.adapters.codeowners import CodeownersFile
from hoglint.cli import Commands, main
from hoglint.compare import BASE_PREDATES, CompareReport
from hoglint.ledger.envelope import EngineError, Framework
from hoglint.ledger.growth import GrowthResult
from hoglint.ledger.listing import WorktreeStatus
from hoglint.ledger.records import FindingRecord, IncompleteRecord, ShownRecord, StoredFindings
from hoglint.ledger.removals import RemovalHit, RemovalResult, RemovalRow
from hoglint.ledger.scan import ScanSummary
from hoglint.lines import LineReport, StagedLines, StagedPolicy
from hoglint.model import FindingStatus, IncompleteCause, IncompleteKind
from hoglint.native.labels import ModuleOwners
from hoglint.output import LINE_REPORT_FORMAT, LINE_SCOPE_FORMAT, dumps, unjudged_json
from hoglint.report import CheckReport, Policy, ReadTimeOwners, View
from native.require import native_module

from model_repo.harness import copy_tree, stub_site
from model_repo.test_hook_lines import CATALOG_API, CATALOG_DEBT_LINES, SHELF_FIX, touch_lines
from model_repo.test_hook_output import (
    DAY,
    FAILING_CLAIMS,
    ONE_FINDING,
    SHELF_COUNTS,
    SUMMARY_KEY,
    blocking_incomplete,
    claim_fails,
    exception_complete,
    exception_no_reason,
    git,
    move_across_products,
    move_in_product,
    one_finding,
    run,
    sixty,
    stale_ledger_line,
    write,
    write_ledger,
)

GOLDEN = Path(__file__).parent / "json"
PAGE = Path(__file__).parents[2] / "hoglint" / "pages" / "json.md"

# The contract, format 1, and format 4 for a line report. A key added, removed or renamed here is a change of the contract.
FORMAT = 1
CHECK_KEYS = {
    "format",
    "command",
    "exit_code",
    "verdict",
    "headline",
    "findings",
    "unknowns",
    "advisory_unknowns",
    "attribution",
    "problems",
    "rules",
    "levels",
    "counts",
    "notes",
    "lines",
}
# Keys a report holds only when there is something to say.
CHECK_KEYS_AT_TIMES = {"unread_modules"}
COMPARE_KEYS = {
    "format",
    "command",
    "exit_code",
    "verdict",
    "headline",
    "base",
    "head",
    "sections",
    "counts",
    "review_required",
    "review",
    "check",
}
REVIEW_KEYS = {"rule", "key", "from", "to", "why"}
REVIEW_REASONS = {"move", "retarget", "export", "exception", "policy", "shrink"}
QUERY_KEYS = {"format", "command", "by", "groups"}
QUERY_GROUP_KEYS = {"key", "counts"}
FINDING_KEYS = {
    "rule",
    "status",
    "blocking",
    "staged",
    "identity",
    "message",
    "path",
    "line",
    "module",
    "owners",
    "subjects",
    "unknown",
    "witnesses",
}
WITNESS_KEYS = {"kind", "path", "line", "column", "surface", "targets"}
UNKNOWN_KEYS = {"rule", "key", "kind", "cause", "blocking", "staged", "reason", "path", "line", "subjects"}
PROBLEM_KEYS = {"kind", "title", "blocking", "rows", "items", "why", "ways", "explain", "notes"}
WAY_KEYS = {"safety", "text"}
RULE_KEYS = {"advisory", "why", "ways", "explain"}
NOTE_KEYS = {"text", "exception", "review_by"}
LINES_KEYS = {
    "outside",
    "blocking",
    "by_rule",
    "debt",
    "debt_advice",
    "recorded_debt",
    "recorded_debt_advice",
    "staged",
    "allowing_exceptions",
    "exception_notice",
    "head_skipped",
}
OUTSIDE_KEYS = {"findings", "problems", "text", "unattributed_unknowns"}
BLOCKING_KEYS = {"findings", "problems"}
BY_RULE_KEYS = {"staged", "outside"}
STAGED_KEYS = {"ledger", "exceptions"}
DELTA_KEYS = {"added", "removed"}
ALLOWING_KEYS = {"exception", "rule", "allows", "widens"}
CHECK_COUNTS = {"new", "advisory", "moved", "accepted", "old_unknowns", "advisory_unknowns"}
BASE_KEYS = {"reference", "failure", "source", "from_store", "note", "growth_skipped"}
HEAD_KEYS = {"source", "from_store"}
SECTION_KEYS = {"title", "fails", "review", "rows", "items"}
COMPARE_COUNTS = {
    "findings_new",
    "findings_resolved",
    "ledger_lines_added",
    "ledger_lines_removed",
    "zero_net_swaps",
    "rule_growth",
    "new_group_edges",
    "old_unknowns",
}
SECTIONS = {
    "findings_resolved",
    "findings_new",
    "ledger_lines_added",
    "ledger_lines_removed",
    "zero_net_swaps",
    "touched_debt",
    "policy_changes",
    "new_group_edges",
    "new_limit_sites",
    "unwatched_files",
    "code_growth",
    "removal_comebacks",
    "removal_records_in_use",
    "clean_package_hits",
    "missing_removal_records",
    "new_crossings",
    "admitted_moves",
    "admitted_retargets",
    "admitted_exports",
    "excepted_growth",
    "policy_allowed_growth",
    "rule_growth",
    "shrink",
    "incomplete_introduced",
    "incomplete_ambiguous",
    "incomplete_exposed",
    "incomplete_inherited",
}
STATUSES = {"new", "advisory", "moved", "accepted"}
VERDICTS = {0: "pass", 1: "fail", 2: "undecided", 3: "not-judged"}
SAFETIES = {"safe", "care", "person", "note"}
PROBLEM_KINDS = {
    "config",
    "unknowns",
    "removal-comeback",
    "removal-record",
    "removal-clean",
    "removal-records-missing",
    "ledger-header",
    "ledger-conflict",
    "ledger-moved",
    "ledger-stale",
    "ledger-growth",
    "ledger-dropped",
    "level-lost",
    "level-new",
    "exception-stale",
    "exception-invalid",
    "claim-failed",
    "claim-unreadable",
    "merge-conflicts",
    "could-not-run",
}

# The lines a text view prints at the line start that the JSON does not mirror, by why not.
UNMIRRORED = {
    "New findings by rule:": "a count of `findings` by rule",
    "Fix each finding, or stop and tell the person.": "advice to whoever runs the hook; a renderer writes its own",
    "Do what each problem below says, or stop and tell the person.": "the same advice, when no finding blocks",
    "What the hook checks and what to do": "a pointer to `hoglint help hook`",
    "Needs a person's review": "a heading over the sections whose `review` is true",
}


def run_json(repo: Path, work: Path, action: Callable[[Commands], int]) -> str:
    """One command in this process, as the CLI runs it with `--json`: its stdout, with the
    summary keys that move with the engine's sources masked."""
    WorktreeStatus.taken.pop(repo.resolve(), None)
    work.mkdir(parents=True, exist_ok=True)
    commands = Commands(repo, work, today=DAY)
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            action(commands)
    finally:
        commands.snapshots.close()
    return SUMMARY_KEY.sub("hoglint-summary-<key>", out.getvalue())


def run_main(repo: Path, *args: str) -> str:
    """The command line in this process: its stdout, for a run that `Commands` would let raise."""
    WorktreeStatus.taken.pop(repo.resolve(), None)
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        main(["--repo", str(repo), *args])
    return out.getvalue()


def check_view(json_out: bool, rerun: str = "hoglint check --index") -> View:
    return View(rerun, all=True, json=json_out)


def hook(json_out: bool) -> Callable[[Commands], int]:
    return lambda c: c.check(index=True, write_ledger=False, changed=False, view=check_view(json_out))


def hook_lines(json_out: bool) -> Callable[[Commands], int]:
    view = View("hoglint check --index", json=json_out)
    return lambda c: c.check(index=True, write_ledger=False, changed=False, view=view, lines=True)


def compare(json_out: bool, all_rows: bool = True) -> Callable[[Commands], int]:
    return lambda c: c.compare("base", View("hoglint compare", all=all_rows, json=json_out))


def debt_on_changed_lines(repo: Path) -> None:
    touch_lines(repo, CATALOG_API, CATALOG_DEBT_LINES)


def config_error(repo: Path) -> None:
    config = repo / "hoglint.toml"
    config.write_text(config.read_text() + "\n[no_such_section]\nkey = 1\n")


def clean(repo: Path) -> None:
    write(repo, "products/inventory/backend/logic/totals.py", "def total(items: list[int]) -> int:\n    return 0\n")


def ledger_dropped(repo: Path) -> None:
    """`ledger shrink` after a fix, then the fix taken back: the commit stages a ledger that drops
    the line of a finding its code still has."""
    original = (repo / SHELF_COUNTS).read_text()
    write(repo, SHELF_COUNTS, SHELF_FIX)
    run(repo, repo.parent / "work-ledger-dropped-shrink", lambda c: c.shrink_ledger())
    write(repo, SHELF_COUNTS, original)


def ledger_growth(repo: Path) -> None:
    """A new finding, and its ledger line recorded with `--record-growth`."""
    one_finding(repo)
    run(repo, repo.parent / "work-ledger-growth-record", lambda c: c.check(False, True, False, True))


# name: (change, the views it runs, committed before compare)
SCENARIOS: dict[str, tuple[Callable[[Path], None], tuple[str, ...]]] = {
    "clean": (clean, ("check",)),
    "one-finding": (one_finding, ("check", "lines")),
    "stale-ledger-line": (stale_ledger_line, ("check",)),
    "claim-fails": (claim_fails, ("check",)),
    "blocking-incomplete": (blocking_incomplete, ("check",)),
    "exception-no-reason": (exception_no_reason, ("check",)),
    "move-in-product": (move_in_product, ("check",)),
    "config-error": (config_error, ("check",)),
    "debt-on-changed-lines": (debt_on_changed_lines, ("lines",)),
    "exception-complete": (exception_complete, ("lines",)),
    "ledger-dropped": (ledger_dropped, ("lines",)),
    "ledger-growth": (ledger_growth, ("lines",)),
    "sixty-findings": (sixty, ("check", "compare")),
    "move-across-products": (move_across_products, ("compare",)),
}


@pytest.fixture(autouse=True)
def full_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests print the full hook's output. With the answer stores off, `check --index
    --lines` runs the full check (hoglint/focused/check.py), never the quick check."""
    monkeypatch.setenv("HOGLINT_NO_ANSWER_CACHE", "1")


@pytest.fixture(scope="module")
def base(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    native_module()
    root = tmp_path_factory.mktemp("json-output")
    repo = root / "base"
    with pytest.MonkeyPatch.context() as patch, stub_site():
        patch.setenv("XDG_CACHE_HOME", str(root / "cache"))
        copy_tree(repo)
        for product in FAILING_CLAIMS:
            (repo / "products" / product / "turbo.json").unlink()
        write(repo, "hoglint.exceptions.toml", "schema = 1\n")
        run_json(repo, root / "work", lambda c: c.check(False, True, False, True))
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "base")
        git(repo, "branch", "base")
        yield repo


@pytest.fixture(scope="module")
def outputs(base: Path) -> dict[str, tuple[str, str]]:
    """Each scenario's views: name.view -> (the JSON, the text of the same view)."""
    found: dict[str, tuple[str, str]] = {}
    with pytest.MonkeyPatch.context() as patch, stub_site():
        patch.setenv("XDG_CACHE_HOME", str(base.parent / "cache"))
        # The full hook's JSON: with the answer stores off, never the quick check's.
        patch.setenv("HOGLINT_NO_ANSWER_CACHE", "1")
        for name, (change, views) in SCENARIOS.items():
            repo = base.parent / name
            shutil.copytree(base, repo, symlinks=True)
            change(repo)
            git(repo, "add", "-A")
            work = base.parent / f"work-{name}"
            if name == "config-error":
                found[f"{name}.check"] = (run_main(repo, "check", "--index", "--json"), "")
            elif "check" in views:
                found[f"{name}.check"] = (run_json(repo, work, hook(True)), run_json(repo, work, hook(False)))
            if "lines" in views:
                found[f"{name}.lines"] = (
                    run_json(repo, work, hook_lines(True)),
                    run_json(repo, work, hook_lines(False)),
                )
            if "compare" in views:
                if name == "move-across-products":
                    run_json(repo, work, write_ledger)
                    git(repo, "add", "-A")
                git(repo, "commit", "-qm", name)
                data = run_json(repo, work, compare(True))
                found[f"{name}.compare"] = (data, run_json(repo, work, compare(False)))
                found[f"{name}.compare-short"] = (data, run_json(repo, work, compare(False, all_rows=False)))
    return found


# The model repository's old unknowns are the same in every scenario: the golden file of the clean
# commit holds them, and the others hold this in their place.
OLD_UNKNOWNS = "the inherited unknowns of clean.check.json"


def old_cause(check: dict[str, Any]) -> str:
    """The cause the old unknowns carry: `inherited`, or `unattributed` in a line-scope run that
    skipped HEAD's summary (`lines.head_skipped`)."""
    lines = check.get("lines")
    return "unattributed" if lines is not None and lines["head_skipped"] else "inherited"


def old_unknowns(check: dict[str, Any]) -> list[tuple[str, str, str]]:
    """(rule, key, reason) of each old unknown, sorted."""
    cause = old_cause(check)
    return sorted((i["rule"], i["key"], i["reason"]) for i in check["unknowns"] if i["cause"] == cause)


def golden_form(name: str, text: str, held: list[tuple[str, str, str]]) -> str:
    """The JSON as its golden file holds it: the clean commit's in full; in the others, the
    inherited unknowns, once they equal the clean commit's, are left out."""
    if name == "clean.check":
        return text
    data = json.loads(text)
    check = data["check"] if data["command"] == "compare" else data
    if check["unknowns"]:
        assert old_unknowns(check) == held, name
        cause = old_cause(check)
        check["unknowns"] = [OLD_UNKNOWNS, *(item for item in check["unknowns"] if item["cause"] != cause)]
    if data["command"] == "compare":
        inherited = data["sections"]["incomplete_inherited"]
        assert sorted((i["rule"], i["key"], i["reason"]) for i in inherited["items"]) == held, name
        inherited["rows"] = inherited["items"] = [OLD_UNKNOWNS]
    return dumps(data)


def test_check_and_compare_print_their_golden_json(outputs: dict[str, tuple[str, str]]) -> None:
    held = old_unknowns(json.loads(outputs["clean.check"][0]))
    golden = {name: golden_form(name, data, held) for name, (data, _) in outputs.items() if not name.endswith("-short")}
    if os.environ.get("HOGLINT_REFRESH_GENERATED"):
        GOLDEN.mkdir(exist_ok=True)
        for name, data in golden.items():
            (GOLDEN / f"{name}.json").write_text(data)
    moved = [name for name, data in golden.items() if (GOLDEN / f"{name}.json").read_text() != data]
    assert moved == []


# ── the schema ──


def check_finding(row: dict[str, Any]) -> None:
    assert set(row) == FINDING_KEYS, row
    assert row["status"] in STATUSES, row
    assert isinstance(row["blocking"], bool), row
    assert row["staged"] in (None, True, False), row
    assert all(set(witness) == WITNESS_KEYS for witness in row["witnesses"]), row


def check_ways(ways: list[dict[str, Any]]) -> None:
    assert all(set(way) == WAY_KEYS and way["safety"] in SAFETIES for way in ways), ways


def check_blocking(data: dict[str, Any]) -> None:
    """The rows a line report marks as blocking are the ones its `lines.blocking` counts."""
    assert data["lines"]["blocking"] == {part: sum(row["blocking"] for row in data[part]) for part in BLOCKING_KEYS}


def check_check(data: dict[str, Any]) -> None:
    assert set(data) - CHECK_KEYS_AT_TIMES == CHECK_KEYS, sorted(data)
    assert data["format"] == (FORMAT if data["lines"] is None else LINE_SCOPE_FORMAT)
    assert data["command"] == "check"
    assert data["verdict"] == VERDICTS[data["exit_code"]]
    for row in data["findings"]:
        check_finding(row)
    for item in [*data["unknowns"], *data["advisory_unknowns"]]:
        assert set(item) == UNKNOWN_KEYS, item
    for problem in data["problems"]:
        assert set(problem) == PROBLEM_KEYS, problem
        assert problem["kind"] in PROBLEM_KINDS, problem
        check_ways(problem["ways"])
    for rule in data["rules"].values():
        assert set(rule) == RULE_KEYS, rule
        check_ways(rule["ways"])
    used = {row["rule"] for row in data["findings"]}
    used |= {item["rule"] for problem in data["problems"] for item in problem["items"] if "rule" in item}
    assert used <= set(data["rules"]), used - set(data["rules"])
    assert set(data["counts"]) == CHECK_COUNTS
    assert all(set(note) == NOTE_KEYS for note in data["notes"])
    if data["attribution"] is not None:
        assert set(data["attribution"]) == {"against", "counts"}
    lines = data["lines"]
    if lines is not None:
        assert set(lines) == LINES_KEYS
        assert set(lines["outside"]) == OUTSIDE_KEYS
        check_blocking(data)
        assert all(set(counts) == BY_RULE_KEYS for counts in lines["by_rule"].values())
        assert set(lines["staged"]) == STAGED_KEYS
        assert all(set(delta) == DELTA_KEYS for delta in lines["staged"].values())
        assert all(set(entry) == ALLOWING_KEYS for entry in lines["allowing_exceptions"])
        assert all(set(key) == {"rule", "identity"} for key in lines["recorded_debt"])
        for row in lines["debt"]:
            check_finding(row)
            assert row["status"] == "accepted"


def test_a_compare_that_judged_nothing_holds_the_keys_of_a_judged_one() -> None:
    data = unjudged_json("compare", "config", ["the config does not read"], 2, "could not judge")
    assert set(data) == COMPARE_KEYS
    assert set(data["base"]) == BASE_KEYS
    assert set(data["head"]) == HEAD_KEYS
    assert (data["base"]["from_store"], data["head"]["from_store"]) == (None, None)
    check_check(data["check"])


def test_every_output_holds_the_keys_of_format_1(outputs: dict[str, tuple[str, str]]) -> None:
    for name, (text, _) in outputs.items():
        data = json.loads(text)
        if name.endswith("-short"):
            continue
        if data["command"] == "check":
            check_check(data)
            continue
        assert set(data) == COMPARE_KEYS, (name, sorted(data))
        assert data["format"] == FORMAT
        assert data["verdict"] == VERDICTS[data["exit_code"]]
        assert set(data["base"]) == BASE_KEYS
        assert set(data["head"]) == HEAD_KEYS
        # `from_store` says in a boolean what `source` says in words, but where the head's code is the
        # base's: there the words say that no base scan ran, whatever the store gave.
        base = data["base"]
        if base["source"].startswith("head code is base code"):
            assert isinstance(base["from_store"], bool), base
        elif base["from_store"] is not None:
            assert base["from_store"] == (not base["source"].endswith("so the full base scan ran")), base
        assert data["head"]["from_store"] == bool(data["head"]["source"]), data["head"]
        assert set(data["sections"]) == SECTIONS, set(data["sections"]) ^ SECTIONS
        assert all(set(section) == SECTION_KEYS for section in data["sections"].values())
        assert set(data["counts"]) == COMPARE_COUNTS
        assert all(set(row) == REVIEW_KEYS and row["why"] in REVIEW_REASONS for row in data["review"])
        reviewed = any(section["review"] and section["rows"] for section in data["sections"].values())
        assert data["review_required"] is reviewed
        check_check(data["check"])


def test_the_page_names_every_key_of_the_contract() -> None:
    page = PAGE.read_text()
    keys = CHECK_KEYS | COMPARE_KEYS | FINDING_KEYS | WITNESS_KEYS | UNKNOWN_KEYS | PROBLEM_KEYS | WAY_KEYS | RULE_KEYS
    keys |= NOTE_KEYS | LINES_KEYS | OUTSIDE_KEYS | CHECK_COUNTS | BASE_KEYS | SECTION_KEYS | COMPARE_COUNTS
    keys |= (
        BLOCKING_KEYS
        | BY_RULE_KEYS
        | STAGED_KEYS
        | DELTA_KEYS
        | ALLOWING_KEYS
        | REVIEW_KEYS
        | REVIEW_REASONS
        | QUERY_KEYS
        | QUERY_GROUP_KEYS
    )
    keys |= CHECK_KEYS_AT_TIMES | SECTIONS | STATUSES | set(VERDICTS.values()) | SAFETIES | PROBLEM_KINDS
    missing = sorted(key for key in keys if f"`{key}`" not in page)
    assert missing == []


def test_each_scenario_shows_what_it_was_written_for(outputs: dict[str, tuple[str, str]]) -> None:
    clean = json.loads(outputs["clean.check"][0])
    assert (clean["exit_code"], clean["problems"]) == (0, [])
    one = json.loads(outputs["one-finding.check"][0])
    blocking = [row for row in one["findings"] if row["blocking"]]
    assert [(row["rule"], row["path"], row["line"]) for row in blocking] == [
        ("core-internals", "posthog/api/price_badge.py", 1)
    ]
    assert one["rules"]["core-internals"]["explain"] == "hoglint explain core-internals"
    stale = json.loads(outputs["stale-ledger-line.check"][0])
    assert [problem["kind"] for problem in stale["problems"]] == ["ledger-stale"]
    assert [item["recorded"] for item in stale["problems"][0]["items"]] == [1, 1]
    config = json.loads(outputs["config-error.check"][0])
    assert (config["exit_code"], [problem["kind"] for problem in config["problems"]]) == (2, ["config"])
    lines = json.loads(outputs["one-finding.lines"][0])
    assert [row["rule"] for row in lines["findings"] if row["blocking"]] == ["core-internals"]
    debt = json.loads(outputs["debt-on-changed-lines.lines"][0])
    assert debt["exit_code"] == 0
    assert len(debt["lines"]["debt"]) > 10  # the text view cuts at 10; the JSON never cuts
    excepted = json.loads(outputs["exception-complete.lines"][0])
    assert (excepted["exit_code"], excepted["lines"]["staged"]["exceptions"]) == (0, {"added": 1, "removed": 0})
    assert excepted["lines"]["allowing_exceptions"] == [
        {"exception": "exception #0 (core-internals)", "rule": "core-internals", "allows": 1, "widens": False}
    ]
    dropped = json.loads(outputs["ledger-dropped.lines"][0])
    assert dropped["exit_code"] == 1
    assert [(p["kind"], p["blocking"]) for p in dropped["problems"] if p["blocking"]] == [("ledger-dropped", True)]
    assert dropped["lines"]["staged"]["ledger"] == {"added": 0, "removed": 1}
    assert (dropped["lines"]["blocking"], dropped["lines"]["outside"]["findings"]) == (
        {"findings": 0, "problems": 1},
        0,
    )
    growth = json.loads(outputs["ledger-growth.lines"][0])
    assert growth["lines"]["recorded_debt"] == [
        {
            "rule": "core-internals",
            "identity": ["products.catalog.backend.logic.pricing.price_for", "posthog.api.price_badge", "import"],
        }
    ]
    sixty_compare = json.loads(outputs["sixty-findings.compare"][0])
    assert len(sixty_compare["sections"]["code_growth"]["items"]) == 55
    assert sixty_compare["sections"]["new_group_edges"]["items"]
    moved = json.loads(outputs["move-across-products.compare"][0])
    assert moved["sections"]["admitted_moves"]["items"]
    kinds = {
        name: [
            (problem["kind"], problem["blocking"]) for problem in json.loads(outputs[f"{name}.check"][0])["problems"]
        ]
        for name in ("claim-fails", "blocking-incomplete", "exception-no-reason", "move-in-product")
    }
    assert kinds == {
        "claim-fails": [("claim-failed", True)],
        "blocking-incomplete": [("unknowns", True)],
        "exception-no-reason": [("exception-invalid", True)],
        "move-in-product": [("ledger-moved", True), ("ledger-stale", True)],
    }
    introduced = json.loads(outputs["blocking-incomplete.check"][0])
    assert introduced["exit_code"] == 2
    assert {(i["cause"], i["blocking"]) for i in introduced["unknowns"] if i["cause"] != "inherited"} == {
        ("introduced", True)
    }
    in_product = json.loads(outputs["move-in-product.check"][0])
    assert {row["status"] for row in in_product["findings"] if row["status"] != "advisory"} == {"moved"}


# ── drift between the text and the JSON ──


def top_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line and not line.startswith((" ", "exit "))]


def unmirrored(line: str) -> bool:
    return any(line.startswith(prefix) for prefix in UNMIRRORED)


COUNTED = re.compile(r"^(?P<title>.+) \((?P<count>\d+)\)$")


def check_lines_match(data: dict[str, Any], text: str, full: bool) -> list[str]:
    """The top-level lines of a check's text that the JSON does not account for. With `full`,
    the text is the full view (`--all`); else the line scope's view."""
    titles = {problem["title"] for problem in data["problems"]}
    # A moved finding prints as a row of its `ledger-moved` problem, not as a headline.
    headlines = {f"{row['rule']}: {row['message']}" for row in data["findings"] if row["status"] != "moved"}
    notes = {note["text"] for note in data["notes"]}
    rows = data["findings"]
    counted = {
        "new findings": sum(1 for row in rows if row["status"] == "new"),
        "advisory rows": sum(1 for row in rows if row["status"] == "advisory"),
        "unknowns": len(data["unknowns"]),
        "advisory unknowns": len(data["advisory_unknowns"]),
    }
    advisory = {
        (row["rule"], row["message"]) for row in rows if row["status"] == "advisory" and row["staged"] is not False
    }
    lines = data["lines"] or {}
    outside = (lines.get("outside") or {}).get("text")
    missing = []
    for line in top_lines(text):
        if line == data["headline"] or line in titles or line in notes or unmirrored(line):
            continue
        said = (outside, lines.get("debt_advice"), lines.get("recorded_debt_advice"), lines.get("exception_notice"))
        if not full and (line in headlines or line in said):
            continue
        if not full and line.startswith("hoglint (advisory, does not block) "):
            rule = line.split(" ")[5]
            if any(rule == r and f": {message}. " in line for r, message in advisory):
                continue
        counts = COUNTED.match(line)
        if counts and counted.get(counts["title"]) == int(counts["count"]):
            continue
        attribution = data["attribution"]
        if attribution and line.startswith(f"unknowns attributed against {attribution['against']}"):
            tally = line.split(": ", 1)[1]
            if all(f"{count} {label}" in tally for label, count in attribution["counts"].items()):
                continue
        level = re.match(r"^level (\S+): (\d+) pass, (\d+) fail$", line)
        if level and data["levels"].get(level[1]) == {"pass": int(level[2]), "fail": int(level[3])}:
            continue
        if line == f"{data['counts']['accepted']} findings accepted by the ledger":
            continue
        missing.append(line)
    if full:
        missing += [f"finding {h}" for h in headlines if f"  {h}" not in text and not h.endswith("None")]
        text_lines = set(text.splitlines())
        for problem in data["problems"]:
            missing += [f"problem row {row}" for row in problem["rows"] if f"  {row}" not in text_lines]
    return missing


def compare_lines_match(data: dict[str, Any], text: str, full: bool) -> list[str]:
    """The top-level lines of compare's text that its JSON does not account for. In the full
    view, the head check's lines that follow are matched against its `check`; the short view's
    head check is the hook's view, which the full view covers."""
    sections = {section["title"]: len(section["rows"]) for section in data["sections"].values()}
    base = data["base"]
    known = {
        data["headline"],
        base["note"],
        f"base scan failed (blocks): {base['failure']}",
        f"base engine could not run (not judged): {base['failure']}",
        f"findings and new pairs are against {base['reference']}",
        f"growth check skipped: {base['growth_skipped']}",
    }
    counts = data["counts"]
    missing = []
    lines = top_lines(text)
    head = next((at for at, line in enumerate(lines) if line.startswith("hoglint: ")), len(lines))
    for line in lines[:head]:
        if line in known or unmirrored(line):
            continue
        # Where the base scan came from differs between two runs: the first fills the store.
        if line.startswith("base summary: ") and base["source"]:
            continue
        if line.startswith("head summary: ") and data["head"]["source"]:
            continue
        if line.startswith("counts: ") and f"findings new {counts['findings_new']}," in line:
            continue
        titled = COUNTED.match(line)
        if titled and sections.get(titled["title"]) == int(titled["count"]):
            continue
        missing.append(line)
    if full:
        text_lines = set(text.splitlines())
        for section in data["sections"].values():
            missing += [f"section row {row}" for row in section["rows"] if f"  {row}" not in text_lines]
    if not full:
        return missing
    check_text = text[text.index(f"\n{lines[head]}\n") :] if head < len(lines) else ""
    return missing + check_lines_match(data["check"], check_text, full=True)


def test_every_text_section_has_a_json_counterpart(outputs: dict[str, tuple[str, str]]) -> None:
    missing = {}
    for name, (data_text, text) in outputs.items():
        data = json.loads(data_text)
        if ".compare" in name:
            missing[name] = compare_lines_match(data, text, full=name.endswith(".compare"))
        elif name.endswith(".lines"):
            missing[name] = check_lines_match(data, text, full=False)
        elif data["problems"] and data["problems"][0]["kind"] == "config":
            continue  # a config error prints on stderr, which this run does not read
        else:
            missing[name] = check_lines_match(data, text, full=True)
    unmatched = {name: lines for name, lines in missing.items() if lines}
    assert unmatched == {}, json.dumps(unmatched, indent=1)[:6000]


# ── determinism ──


def test_the_json_does_not_depend_on_the_order_of_the_summary_rows(
    base: Path, outputs: dict[str, tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    with_status = StoredFindings.with_status
    monkeypatch.setattr(StoredFindings, "with_status", lambda self, status: with_status(self, status)[::-1])
    with stub_site():
        monkeypatch.setenv("XDG_CACHE_HOME", str(base.parent / "cache"))
        repo = base.parent / "one-finding"
        reversed_rows = run_json(repo, base.parent / "work-reversed", hook(True))
    assert reversed_rows == outputs["one-finding.check"][0]


def test_a_live_run_and_a_stored_summary_print_the_same_json(base: Path, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(base, repo, symlinks=True)
    one_finding(repo)
    git(repo, "add", "-A")
    with pytest.MonkeyPatch.context() as patch, stub_site():
        patch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
        live = run_json(repo, tmp_path / "work", hook(True))
        stored = run_json(repo, tmp_path / "work", hook(True))
    assert live == stored
    assert json.loads(live)["exit_code"] == 1


# ── the command line ──


def test_the_cli_prints_json_and_keeps_its_exit_code(base: Path, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(base, repo, symlinks=True)
    one_finding(repo)
    git(repo, "add", "-A")
    WorktreeStatus.taken.pop(repo.resolve(), None)
    out = io.StringIO()
    with pytest.MonkeyPatch.context() as patch, stub_site(), contextlib.redirect_stdout(out):
        patch.setenv("XDG_CACHE_HOME", str(base.parent / "cache"))
        code = main(["--repo", str(repo), "check", "--index", "--lines", "--json"])
    data = json.loads(out.getvalue())
    assert (code, data["exit_code"], data["format"]) == (1, 1, LINE_SCOPE_FORMAT)


@pytest.mark.parametrize("flags", [["--rule", "core-internals"], ["--write-ledger"], ["--changed"]])
@pytest.mark.parametrize("json_flag", [["--json"], ["--json-out", "report.json"]], ids=["json", "json-out"])
def test_json_refuses_a_flag_that_would_cut_or_change_it(
    flags: list[str], json_flag: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["check", *json_flag, *flags])
    assert stopped.value.code == 2
    assert "--json" in capsys.readouterr().err


def run_cli(repo: Path, *args: str) -> tuple[int, str, str]:
    """The command line in this process: its exit code, stdout and stderr."""
    WorktreeStatus.taken.pop(repo.resolve(), None)
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(["--repo", str(repo), *args])
    return code, out.getvalue(), err.getvalue()


@pytest.mark.parametrize(
    ("change", "code", "full_format", "file_format"),
    [(one_finding, 1, LINE_SCOPE_FORMAT, LINE_REPORT_FORMAT), (config_error, 2, FORMAT, FORMAT)],
    ids=["one-finding", "staged-config-error"],
)
def test_hook_file_projects_full_json_and_preserves_text(
    base: Path, tmp_path: Path, change: Callable[[Path], None], code: int, full_format: int, file_format: int
) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(base, repo, symlinks=True)
    change(repo)
    git(repo, "add", "-A")
    target = tmp_path / "report.json"
    with pytest.MonkeyPatch.context() as patch, stub_site():
        patch.setenv("XDG_CACHE_HOME", str(base.parent / "cache"))
        printed = run_cli(repo, "check", "--index", "--lines", "--json-out", str(target))
        as_json = run_cli(repo, "check", "--index", "--lines", "--json")
        as_text = run_cli(repo, "check", "--index", "--lines")
    assert (printed[0], as_json[0], as_text[0]) == (code, code, code)
    full = json.loads(as_json[1])
    assert full["format"] == full_format
    assert set(full) == CHECK_KEYS
    assert json.loads(target.read_text())["format"] == file_format
    assert target.read_text() == dumps(projected(full))
    assert (printed[1], printed[2]) == (as_text[1], as_text[2])
    assert printed[1] + printed[2]
    assert full["exit_code"] == code


def test_json_out_that_cannot_be_written_keeps_the_verdict(base: Path, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(base, repo, symlinks=True)
    one_finding(repo)
    git(repo, "add", "-A")
    target = tmp_path / "no-such-directory" / "report.json"
    with pytest.MonkeyPatch.context() as patch, stub_site():
        patch.setenv("XDG_CACHE_HOME", str(base.parent / "cache"))
        code, out, err = run_cli(repo, "check", "--index", "--lines", "--json-out", str(target))
    assert code == 1
    assert out.startswith("hoglint: this commit is blocked: 1 new finding.")
    assert err.splitlines() == [f"hoglint: could not write the JSON report to {target}: No such file or directory"]


def test_json_out_that_cannot_be_encoded_keeps_the_verdict(base: Path, tmp_path: Path) -> None:
    """A write that fails to encode, as on a locale whose encoding has no form for a character of
    the report, costs one line on stderr; the check's exit code stays."""
    repo = tmp_path / "repo"
    shutil.copytree(base, repo, symlinks=True)
    one_finding(repo)
    git(repo, "add", "-A")
    target = tmp_path / "report.json"
    written: list[str | None] = []

    def write_text(self: Path, data: str, encoding: str | None = None, *_: object, **__: object) -> int:
        written.append(encoding)
        raise UnicodeEncodeError("ascii", data, 0, 1, "ordinal not in range(128)")

    with pytest.MonkeyPatch.context() as patch, stub_site():
        patch.setenv("XDG_CACHE_HOME", str(base.parent / "cache"))
        patch.setattr(Path, "write_text", write_text)
        code, out, err = run_cli(repo, "check", "--index", "--lines", "--json-out", str(target))
    assert code == 1
    assert out.startswith("hoglint: this commit is blocked: 1 new finding.")
    assert written == ["utf-8"]
    assert len(err.splitlines()) == 1
    assert err.startswith(f"hoglint: could not write the JSON report to {target}: "), err


def test_json_out_of_a_run_that_could_not_run_says_so(
    base: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: object, **__: object) -> int:
        raise EngineError("the engine stopped")

    monkeypatch.setattr(cli.Commands, "check", fail)
    target = tmp_path / "report.json"
    target.write_text("an earlier run's report")
    code, out, _ = run_cli(base, "check", "--index", "--lines", "--json-out", str(target))
    data = json.loads(target.read_text())
    assert (code, out) == (3, "")
    assert (data["exit_code"], data["verdict"]) == (3, "not-judged")
    assert [(p["kind"], p["blocking"]) for p in data["problems"]] == [("could-not-run", False)]
    check_check(data)


def test_json_and_json_out_are_one_or_the_other(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["check", "--index", "--json", "--json-out", "report.json"])
    assert stopped.value.code == 2
    assert "--json-out" in capsys.readouterr().err


# ── cases the model repository's scenarios do not reach: report objects made by hand ──


class NoOwners:
    def of_module(self, owner: str) -> tuple[str, ...]:
        return ()


# The reports read owners only to print them; these rows have none.
OWNERS = cast(ReadTimeOwners, NoOwners())
POLICY = Policy({}, "hoglint.ledger", "hoglint.exceptions.toml", "hoglint.toml")


def extractor_unknown(path: str, line: int) -> IncompleteRecord:
    return IncompleteRecord(
        "model-crossings",
        "core.api",
        "a part of hoglint failed here",
        IncompleteCause.EXTRACTOR,
        ("core.api",),
        "m",
        IncompleteKind.NOT_MODELLED,
        path,
        line,
    )


def no_head() -> None:
    """HEAD's scan of a repository with no commit yet."""
    return


def test_at_exit_3_of_the_line_scope_nothing_blocks() -> None:
    # The only thing the commit owns is code a part of hoglint failed on: the commit continues.
    summary = ScanSummary(incomplete=[extractor_unknown("core/api.py", 3)])
    staged = StagedLines(added={"core/api.py": {3}}, paths={"core/api.py"})
    report = LineReport(
        summary,
        OWNERS,
        DAY,
        POLICY,
        View(),
        None,
        [],
        frozenset(),
        None,
        staged,
        no_head,
        StagedPolicy(),
    )
    data = report.to_json()
    assert (data["exit_code"], data["verdict"]) == (3, "not-judged")
    assert [(p["kind"], p["blocking"]) for p in data["problems"]] == [("unknowns", False)]
    assert [(u["cause"], u["staged"], u["blocking"]) for u in data["unknowns"]] == [("extractor", True, False)]
    assert data["headline"] == report.render().splitlines()[0]


@pytest.mark.parametrize(("cause", "caused"), [(IncompleteCause.INTRODUCED, True), (IncompleteCause.EXTRACTOR, False)])
def test_an_unknown_off_the_staged_lines_that_the_commit_introduced_may_be_its_own(
    cause: IncompleteCause, caused: bool
) -> None:
    # The commit edits another file; the unknown is new against HEAD only when its cause says so.
    item = dataclasses.replace(extractor_unknown("core/api.py", 3), cause=cause)
    staged = StagedLines(added={"core/other.py": {1}}, paths={"core/other.py"})
    report = LineReport(
        ScanSummary(incomplete=[item]),
        OWNERS,
        DAY,
        POLICY,
        View(),
        None,
        [],
        frozenset(),
        None,
        staged,
        no_head,
        StagedPolicy(),
    )
    text = report.to_json()["lines"]["outside"]["text"]
    assert text.startswith("1 problem outside your staged lines will fail CI"), text
    assert ("This commit may have caused it" in text) == caused, text


def test_at_exit_3_an_unstaged_config_error_prints_a_problem_that_does_not_block(base: Path, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(base, repo, symlinks=True)
    config_error(repo)
    git(repo, "commit", "-qam", "a broken config")
    clean(repo)
    git(repo, "add", "-A")
    with pytest.MonkeyPatch.context() as patch, stub_site():
        patch.setenv("XDG_CACHE_HOME", str(base.parent / "cache"))
        data = json.loads(run_main(repo, "check", "--index", "--lines", "--json"))
    assert (data["exit_code"], data["verdict"]) == (3, "not-judged")
    assert [(p["kind"], p["blocking"]) for p in data["problems"]] == [("config", False)]
    check_check(data)


def removal_result() -> RemovalResult:
    row = RemovalRow(
        "public-surface",
        ("billing.models.Invoice", "core.api"),
        "core.api",
        "core",
        ("billing.models.Invoice",),
        "billing.models.Invoice",
        "billing",
        "billing.models",
        False,
        "core/api.py",
        4,
    )
    return RemovalResult(
        hits=[
            RemovalHit("comeback", row, "core/api.py:4 uses billing.models.Invoice again"),
            RemovalHit("clean", row, "core takes its first row at core/api.py:4"),
        ],
        missing_records=[("public-surface", "core", "billing.models.Invoice")],
    )


def test_removal_hits_are_problems_of_check_and_sections_of_compare() -> None:
    check = CheckReport(ScanSummary(), OWNERS, DAY, POLICY, View(all=True), removals=removal_result())
    data = check.to_json()
    assert data["exit_code"] == 1
    kinds = [(p["kind"], p["blocking"], len(p["items"])) for p in data["problems"]]
    assert kinds == [("removal-comeback", True, 1), ("removal-clean", True, 1), ("removal-records-missing", True, 1)]
    assert data["problems"][0]["items"][0]["path"] == "core/api.py"
    assert data["problems"][2]["items"] == [
        {"rule": "public-surface", "package": "core", "origin": "billing.models.Invoice"}
    ]
    text = check.render()
    assert all(f"  {row}" in text.splitlines() for p in data["problems"] for row in p["rows"])

    compare = CompareReport(removals=removal_result(), removals_rerun="hoglint check --write-ledger --base base")
    sections = compare.to_json(1, data)["sections"]
    full = compare.render_all().splitlines()
    for key in ("removal_comebacks", "clean_package_hits", "missing_removal_records"):
        section = sections[key]
        assert section["fails"], key
        assert section["items"], key
        assert f"{section['title']} ({len(section['rows'])})" in full
        assert all(f"  {row}" in full for row in section["rows"])
    assert sections["removal_records_in_use"]["rows"] == []


@pytest.mark.parametrize(
    ("failure", "not_judged", "note", "code", "verdict"),
    [
        # the base pins no engine: compare cannot decide
        ("the base pins no hoglint", False, "", 2, "undecided"),
        # the base engine cannot install, start or answer: the change was not judged
        ("the base engine failed", True, "", 3, "not-judged"),
        ("", False, BASE_PREDATES, 0, "pass"),
    ],
    ids=["base-unpinned", "base-engine-failed", "base-predates"],
)
def test_the_base_of_compare_says_why_it_was_not_scanned(
    failure: str, not_judged: bool, note: str, code: int, verdict: str
) -> None:
    skipped = "the base engine could not run, so growth is unknown" if failure else "the base commit predates hoglint"
    report = CompareReport(
        base_failure=failure, base_not_judged=not_judged, base_note=note, growth=GrowthResult(skipped=skipped)
    )
    assert report.exit_code(False) == code
    # a blocking unknown of the head's own run is an answer about the code, whatever the base
    assert report.exit_code(False, head_blocking=True) == 2
    data = report.to_json(code, CheckReport(ScanSummary(), OWNERS, DAY, POLICY, View()).to_json())
    assert (data["verdict"], data["base"]["failure"], data["base"]["note"]) == (verdict, failure, note)
    assert data["base"]["growth_skipped"] == skipped
    assert data["base"]["from_store"] is None
    assert data["headline"] == report.render(code, "hoglint compare --base base").splitlines()[0]
    assert ("the base scan failed" in data["headline"]) == (bool(failure) and not not_judged)
    assert ("the base engine could not run" in data["headline"]) == not_judged


def test_an_index_with_merge_conflicts_prints_an_undecided_object(base: Path, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(base, repo, symlinks=True)
    git(repo, "checkout", "-qb", "other")
    write(repo, *ONE_FINDING)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "other side")
    git(repo, "checkout", "-q", "-")
    write(repo, ONE_FINDING[0], "VALUE = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "this side")
    # The merge exits 1 on the conflict, so it runs without `git`'s check. It needs an identity
    # of its own: a runner whose host name gives no email refuses to merge before it starts.
    identity = ["-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "-C", str(repo), *identity, "merge", "-q", "other"], capture_output=True, check=False)
    unmerged = subprocess.run(["git", "-C", str(repo), "ls-files", "-u"], capture_output=True, text=True, check=True)
    assert unmerged.stdout, "the merge did not leave a conflict"
    with pytest.MonkeyPatch.context() as patch, stub_site():
        patch.setenv("XDG_CACHE_HOME", str(base.parent / "cache"))
        data = json.loads(run_main(repo, "check", "--index", "--json"))
    assert (data["exit_code"], data["verdict"]) == (2, "undecided")
    assert [problem["kind"] for problem in data["problems"]] == ["merge-conflicts"]
    check_check(data)


def test_the_short_view_of_compare_builds_no_row_data(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_: object) -> dict[str, Any]:
        raise AssertionError("the short view built a row's data")

    monkeypatch.setattr(compare_module, "key_json", refuse)
    report = CompareReport(resolved=[("public-surface", ("billing.models.Invoice", "core.api"))])
    assert "resolved 1" in report.render(0, "hoglint compare --base base")
    assert "findings resolved (1)" in report.render_all()


def projected(full):
    if full.get("lines") is None:
        return full
    result = {k: full[k] for k in ("command", "exit_code", "verdict", "attribution", "counts")}
    result["format"] = LINE_REPORT_FORMAT
    result["lines"] = {k: full["lines"][k] for k in ("outside", "head_skipped", "blocking", "by_rule", "staged")}
    result["problems"] = [{"kind": p["kind"], "blocking": True} for p in full["problems"] if p["blocking"]]
    result["findings"] = [
        {k: row[k] for k in ("rule", "identity", "status", "staged", "blocking", "owners", "path", "line")}
        for row in full["findings"]
        if row["blocking"] or (row["status"] == "advisory" and row["staged"])
    ]
    result["unknowns"] = [
        {k: row[k] for k in ("rule", "key", "reason", "staged", "blocking", "path", "line")}
        for row in full["unknowns"]
        if row["blocking"]
    ]
    return result


def reader(data: dict[str, Any]) -> tuple:
    rows = [*data["findings"], *data["unknowns"]]
    unique: dict[str, dict[str, Any]] = {}
    for row in rows:
        identity = row.get("identity") or row.get("key") or ""
        fields = identity if isinstance(identity, list) else [identity]
        if row["blocking"]:
            unique.setdefault(sha256("\0".join([row["rule"], *map(str, fields)]).encode()).hexdigest(), row)
    lines = data["lines"]
    return (
        list(unique)[:100],
        [(r["rule"], "reason" in r, r.get("owners", [])) for r in unique.values()],
        [r["rule"] for r in data["findings"] if r["status"] == "advisory" and r["staged"]],
        [p["kind"] for p in data["problems"] if p["blocking"]],
        lines["outside"],
        lines["staged"],
        lines["by_rule"],
        data["attribution"],
    )


def test_projected_owners(base: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(base, repo, symlinks=True)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("HOGLINT_PACK_MEMO", "off")
    one_finding(repo)
    touch_lines(repo, "posthog/api/routing.py", (1,))
    preset = repo / "tools/hoglint/presets/posthog.toml"
    original = preset.read_text()
    write(repo, "ALT", "*.py @third\n")
    root = repo / "hoglint.toml"
    start = root.read_text()
    target = tmp_path / "file"
    calls = set()
    original_owners = []
    init = ReadTimeOwners.__init__

    def remember(self, config, modules, root):
        init(self, config, modules, root)
        original_owners.append((self, modules))

    monkeypatch.setattr(ReadTimeOwners, "__init__", remember)
    find = ModuleOwners.find
    sizes = []

    def track(self, owner):
        calls.add(owner)
        sizes.append(len(self.modules))
        return find(self, owner)

    monkeypatch.setattr(ModuleOwners, "find", track)

    def check(owner: str):
        git(repo, "add", "-A")
        calls.clear()
        sizes.clear()
        code, text, err = run_cli(repo, "check", "--index", "--lines", "--json-out", str(target))
        assert code == 1, (code, text, err)
        looked = calls.copy()
        assert original_owners
        assert all(owners.modules is modules for owners, modules in original_owners)
        assert max(sizes) <= len(looked)
        full = json.loads(run_cli(repo, "check", "--index", "--lines", "--json")[1])
        small = json.loads(target.read_text())
        assert target.read_text() == dumps(projected(full))
        assert reader(full) == reader(small)
        assert any(row["status"] == "advisory" for row in small["findings"])
        assert owner in {o for row in small["findings"] if row["blocking"] for o in row["owners"]}
        assert looked <= {
            row["module"]
            for row in full["findings"]
            if row["blocking"] or (row["status"] == "advisory" and row["staged"])
        }

    with stub_site():
        for team in ("alpha", "beta"):
            preset.write_text(
                original + f'\n[[assign]]\nmatch = "{ONE_FINDING[0]}"\nset = {{ owners = ["@{team}"] }}\n'
            )
            check("@" + team)
        preset.write_text(original)
        provider = '\n[providers.codeowners]\nuse = "codeowners"\nfile = "CODEOWNERS"\nsets = ["owners"]\n'
        root.write_text(start + provider)
        for label in ("first", "second"):
            write(repo, "CODEOWNERS", "*.py @" + label + "\n")
            check("@" + label)
        root.write_text(start + provider.replace("CODEOWNERS", "ALT"))
        check("@third")
        monkeypatch.setattr(Framework, "digest", staticmethod(lambda *args: "new-version"))
        monkeypatch.setattr(CodeownersFile, "owners", lambda *_: frozenset({"@updated"}))
        check("@updated")


def test_hook_skips_unstaged_advisory_records(monkeypatch: pytest.MonkeyPatch) -> None:
    def advisory(path: str, line: int) -> FindingRecord:
        shown = ShownRecord("message", path, line) if path else None
        return FindingRecord("hint", (path,), FindingStatus.NEW, shown, (), "", ("new",), False, False)

    rows = [advisory("old.py", 1), advisory("new.py", 0), advisory("", 0)]
    summary = ScanSummary(findings=StoredFindings.of(rows), advisory=frozenset({"hint"}), modules={"new": "new.py"})
    staged = StagedLines(new_files={"new.py"}, paths={"new.py"})

    def report() -> LineReport:
        return LineReport(
            summary, OWNERS, DAY, POLICY, View(), None, [], frozenset(), None, staged, no_head, StagedPolicy()
        )

    expected = report().hook_json()
    assert expected["counts"]["advisory"] == 3
    assert len(expected["findings"]) == 2
    decode = FindingRecord.from_json

    def track(row):
        result = decode(row)
        assert result != rows[0]
        return result

    monkeypatch.setattr(FindingRecord, "from_json", staticmethod(track))
    scoped = report()
    scoped.render()
    assert scoped.hook_json() == expected


@pytest.mark.parametrize(("case", "code"), [("unknown", 2), ("extractor", 3), ("dropped", 1), ("moved", 0)])
def test_hook_projection_edges(case: str, code: int) -> None:
    path = "core/api.py"
    staged = StagedLines(added={path: {3}}, paths={path})
    changes = StagedPolicy()
    moved = frozenset()
    if case in {"unknown", "extractor"}:
        item = extractor_unknown(path, 3)
        if case == "unknown":
            item = dataclasses.replace(item, cause=IncompleteCause.INTRODUCED)
        summary = ScanSummary(incomplete=[item])
    else:
        shown = ShownRecord("message", path, 3 if case == "moved" else 1)
        row = FindingRecord("required", ("api",), FindingStatus.NEW, shown, (), "", ("core.api",), False, False)
        summary = ScanSummary(findings=StoredFindings.of([row]), lines={row.key: 1})
        if case == "moved":
            moved = frozenset({row.key})
        else:
            staged = StagedLines(paths={POLICY.ledger})
            changes = StagedPolicy(ledger_removed=((row.key, 1, 0),))
    report = LineReport(summary, OWNERS, DAY, POLICY, View(), None, [], moved, None, staged, no_head, changes)
    full = report.to_json()
    assert full["exit_code"] == code
    if case == "moved":
        assert [(f["status"], f["staged"], f["blocking"]) for f in full["findings"]] == [("moved", True, False)]
    elif case == "dropped":
        assert [(p["kind"], p["blocking"]) for p in full["problems"]] == [("ledger-dropped", True)]
    else:
        assert [(u["staged"], u["blocking"], u["reason"]) for u in full["unknowns"]] == [
            (True, code == 2, "a part of hoglint failed here")
        ]
        assert [p["blocking"] for p in full["problems"]] == [code == 2]
    compact = report.hook_json()
    assert compact == projected(full)
    assert reader(compact) == reader(full)
