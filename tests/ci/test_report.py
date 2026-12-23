"""`hoglint ci report`.

The fixtures are real Hoglint 0.3.4 JSON, captured in a large Django monorepo. Long lists are cut:
`findings` keeps every row of a rule that can block and a few advisory rows, `unknowns` keeps the
new ones and two inherited ones, and `rules` keeps the rules those rows name. Everything else is
verbatim.
- compare: `compare --base <base> --json` with ci_probe.py added (an advisory crossing, a blocking
  model use and a dynamic import) and a Django import added to a contracts module at line 21,
  exit 2. compare.diff is the same change at zero context.
- clean.check: `check --json`, exit 0.
- stale.check: `check --json` with one ledger count raised, exit 1.
- config-error.check: `check --json` with an unknown section in hoglint.toml, exit 2, and its stderr.

The golden files hold what the report prints for the compare and the stale check.
"""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

import pytest

from hoglint.ci.github import workflow_command
from hoglint.ci.report import ChangedLines, CiReport, GitDiff, GitHubReport, Row, run_report
from hoglint.cli import main
from hoglint.output import LINE_SCOPE_FORMAT

FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN = Path(__file__).parent / "golden"

PROBE = "products/visual_review/backend/logic/ci_probe.py"
CONTRACTS = "products/visual_review/backend/facade/contracts.py"
BASE = "HEAD^1"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


def golden(name: str) -> str:
    return (GOLDEN / name).read_text()


def report(output: str, diff: str = "", stderr: str = "", status: int = 1, base: str | None = None) -> CiReport:
    return CiReport(output, stderr, status, ChangedLines.of(diff), base)


def compare_report() -> CiReport:
    return report(fixture("compare.json"), fixture("compare.diff"), status=2, base=BASE)


# The intro names the headings too, so a heading counts only on a line of its own.
def section(summary: str, heading: str, next_heading: str) -> str:
    return summary.split(f"\n{heading}\n", 1)[1].split(f"\n{next_heading}\n", 1)[0]


def with_compare_section(key: str, rows: list[str], items: list[dict[str, str]]) -> str:
    data = json.loads(fixture("compare.json"))
    data["sections"][key]["rows"] = rows
    data["sections"][key]["items"] = items
    return json.dumps(data)


def git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


class TestGolden:
    def test_the_compare_report_prints_its_golden_summary_annotations_and_log(self) -> None:
        ci = compare_report()
        assert ci.summary() == golden("compare.summary.md")
        assert "\n".join(ci.annotations()) + "\n" == golden("compare.annotations.txt")
        assert ci.log() + "\n" == golden("compare.log.txt")

    def test_a_check_with_a_stale_ledger_line_prints_its_golden_summary(self) -> None:
        assert report(fixture("stale.check.json")).summary() == golden("stale.check.summary.md")


class TestCiReport:
    def test_rows_on_changed_lines_warn_and_an_advisory_row_there_is_a_notice(self) -> None:
        annotations = compare_report().annotations()
        heads = [line.split("::")[1] for line in annotations]
        assert heads == [
            f"warning file={CONTRACTS},line=21,title=hoglint contracts-no-django",
            f"warning file={PROBE},line=7,title=hoglint model-crossings",
            f"warning file={PROBE},line=7,title=hoglint dynamic-imports",
            f"notice file={PROBE},line=3,title=hoglint public-surface (advisory)",
        ]
        contracts = annotations[0].split("::", 2)[2].split("%0A")
        assert contracts[0].startswith("products.visual_review.backend.facade.contracts reaches django.db.models")
        assert contracts[1].startswith("why: A contracts module must import without Django.")
        assert contracts[2].startswith("fix (needs care): ")
        assert "write each name out" in annotations[2]

    def test_an_advisory_row_carries_its_rule_s_ways_out_from_the_policy(self) -> None:
        notice = compare_report().annotations()[3].split("::", 2)[2].split("%0A")
        assert notice[0].endswith("which is not exported to it. Does not block.")
        assert (
            notice[1] == "fix (safe): If the facade of the product exports the same object, import it from the facade."
        )

    def test_an_advisory_unknown_on_a_changed_line_is_a_notice_a_row_and_a_count(self) -> None:
        data = json.loads(fixture("compare.json"))
        unknown = {
            "rule": "public-surface",
            "key": "products.visual_review.backend.logic.ci_probe|unresolved|thing",
            "kind": "unresolved",
            "cause": "advisory",
            "blocking": False,
            "staged": None,
            "reason": "name 'thing' did not resolve",
            "path": PROBE,
            "line": 5,
            "subjects": [],
        }
        data["check"]["advisory_unknowns"] = [unknown, {**unknown, "path": "products/other.py", "line": 9}]
        data["check"]["counts"]["advisory_unknowns"] = 2
        ci = report(json.dumps(data), fixture("compare.diff"), status=2, base=BASE)

        notices = [line for line in ci.annotations() if line.startswith(f"::notice file={PROBE},line=5,")]
        assert len(notices) == 1
        assert notices[0].split("::", 2)[2].split("%0A")[:2] == [
            "name 'thing' did not resolve. Does not block.",
            "fix (safe): If the facade of the product exports the same object, import it from the facade.",
        ]
        summary = ci.summary()
        reports = section(summary, "**From this PR: reports only**", "**From this PR: for a person's review**")
        row = f"public-surface [advisory, unresolved] {PROBE}:5: name 'thing' did not resolve"
        assert row in reports.splitlines()
        assert "products/other.py" not in summary
        assert summary.rstrip().endswith("Advisory rows, which never block: 4864, and 2 advisory unknowns.")
        log = ci.log().splitlines()
        assert f"  {row}" in log
        assert log[-1] == "advisory rows in the repo: 4864, and 2 advisory unknowns"

    def test_an_advisory_rule_with_no_ways_out_says_ci_records_the_row(self) -> None:
        data = json.loads(fixture("compare.json"))
        data["check"]["rules"]["public-surface"]["ways"] = []
        ci = report(json.dumps(data), fixture("compare.diff"), status=2, base=BASE)
        assert ci.annotations()[3].endswith(
            "Does not block.%0ACI records it. `hoglint explain public-surface` says what it reports."
        )

    def test_the_summary_says_only_the_rows_that_will_block_block(self) -> None:
        summary = compare_report().summary()
        blocks = section(summary, "**From this PR: blocks**", "**From this PR: reports only**")
        reports = section(summary, "**From this PR: reports only**", "**From this PR: for a person's review**")
        assert "code growth (fails) (2)" in blocks
        assert "a package with no row of the rule takes its first (fails) (1)" in blocks
        assert f"  at {CONTRACTS}:21  [team-devex]" in blocks.splitlines()
        assert "dynamic-imports [introduced, not-modelled] " in blocks
        assert "incomplete, introduced" not in blocks
        assert "public-surface: " not in blocks
        assert f"  at {PROBE}:3  [team-devex]" in reports.splitlines()
        assert "  fix (safe): If the facade of the product exports the same object" in reports
        assert "products/alerts/backend/facade/contracts.py" not in summary
        assert "contracts-no-django" not in reports
        assert summary.rstrip().endswith("Advisory rows, which never block: 4864.")

    def test_what_a_person_reviews_is_apart_from_what_blocks(self) -> None:
        summary = compare_report().summary()
        before, rest = summary.split("**From this PR: for a person's review**")
        review = rest.split("**Not on lines this PR changes**")[0]
        titles = [
            "ledger lines added (21)",
            "policy entries changed (7)",
            "new group edges (pair, kind, context) (2)",
            "new or changed limit sites: the reading does not follow them (a person's review; never blocks) (1)",
            "debt the new scanner, policy or environment no longer sees (review) (11)",
        ]
        assert all(title in review.splitlines() for title in titles)
        assert not any(title in before for title in titles)
        assert "existing debt in touched modules" not in summary

    def test_growth_a_new_exception_allows_is_for_a_person_s_review(self) -> None:
        row = "public-surface products.x.backend.models.Thing reference core: 0 -> 1"
        output = with_compare_section("excepted_growth", [row], [{"rule": "public-surface"}])
        summary = report(output, fixture("compare.diff"), status=2, base=BASE).summary()
        review = section(summary, "**From this PR: for a person's review**", "**Not on lines this PR changes**")
        assert "code growth a new exception allows (needs a person's review) (1)" in review
        assert f"  {row}" in review.splitlines()

    def test_a_problem_that_does_not_block_stays_out_of_what_blocks(self) -> None:
        data = json.loads(fixture("stale.check.json"))
        data["problems"][0]["blocking"] = False
        summary = report(json.dumps(data)).summary()
        assert "**Problems that block**" not in summary
        assert "hoglint.ledger records" not in summary

    def test_a_failed_base_scan_is_a_problem_that_blocks(self) -> None:
        data = json.loads(fixture("compare.json"))
        data["base"]["failure"] = "the base engine hoglint==0.3.3 did not install"
        summary = report(json.dumps(data), "", status=2, base=BASE).summary()
        problems = section(summary, "**Problems that block**", "**From this PR: blocks**")
        assert "base scan failed (blocks): the base engine hoglint==0.3.3 did not install" in problems

    def test_the_line_that_leaves_every_module_unread_leads_the_problems(self) -> None:
        data = json.loads(fixture("compare.json"))
        text = "posthog/api/module_files.py:3: hoglint cannot tell which modules this line changes."
        data["check"]["unread_modules"] = {"path": PROBE, "line": 3, "others": 0, "text": text}
        summary = report(json.dumps(data), "", status=2, base=BASE).summary()
        problems = section(summary, "**Problems that block**", "**From this PR: blocks**")
        assert next(line for line in problems.splitlines() if line and not line.startswith("`")) == text
        assert summary.count(text) == 1

    def test_a_row_off_the_changed_lines_still_blocks(self) -> None:
        summary = report(fixture("compare.json"), "", status=2, base=BASE).summary()
        others = summary.split("\n**Not on lines this PR changes**\n")[1]
        assert "These rows block as well. Each one is reached through other files, or comes from the base." in others
        assert f"contracts-no-django at {CONTRACTS}:21: " in others

    def test_a_new_row_that_does_not_block_is_apart_from_the_rows_that_block(self) -> None:
        # `check --lines --json`: a new finding off the staged lines carries `blocking: false`.
        check = json.loads(fixture("compare.json"))["check"]
        check["format"] = LINE_SCOPE_FORMAT
        for row in [*check["findings"], *check["unknowns"]]:
            row["blocking"] = False
        ci = report(json.dumps(check), fixture("compare.diff"), status=0)

        summary = ci.summary()
        assert summary.split("\n")[0] == "`hoglint check` exited 0: nothing blocks."
        assert "block as well" not in summary
        assert (
            section(summary, "**From this PR: blocks**", "**From this PR: reports only**").strip().endswith("- None.")
        )
        quiet = summary.split("\n**New rows that do not block in this run**\n")[1]
        assert f"  at {CONTRACTS}:21  [team-devex]" in quiet.splitlines()
        assert "dynamic-imports [introduced, not-modelled] " in quiet
        heads = [line.split("::")[1] for line in ci.annotations()]
        assert heads[:3] == [
            f"notice file={CONTRACTS},line=21,title=hoglint contracts-no-django",
            f"notice file={PROBE},line=7,title=hoglint model-crossings",
            f"notice file={PROBE},line=7,title=hoglint dynamic-imports",
        ]
        assert (
            "Does not block in this run.%0Awhy: A contracts module must import without Django." in ci.annotations()[0]
        )

    def test_an_unknown_takes_the_guidance_of_the_first_problem_that_lists_its_key(self) -> None:
        data = json.loads(fixture("compare.json"))
        check = data["check"]
        unknown = check["unknowns"][0]
        problem = {"kind": "unknowns", "title": "t", "blocking": True, "rows": [], "notes": [], "ways": []}
        check["problems"] = [
            {**problem, "items": [{"key": "other"}], "why": "not this one", "explain": None},
            {**problem, "items": [{"key": unknown["key"]}], "why": "this one", "explain": None},
            {**problem, "items": [{"key": unknown["key"]}], "why": "a later one", "explain": None},
        ]
        ci = report(json.dumps(data))
        assert ci.row_guidance(Row.of_unknown(unknown)) == ["  why: this one"]
        assert ci.row_guidance(Row.of_unknown({**unknown, "key": "unlisted"})) == [
            "  see: hoglint explain dynamic-imports"
        ]

    @pytest.mark.parametrize(
        ("output", "status", "base", "intro"),
        [
            pytest.param(
                "compare.json",
                2,
                BASE,
                "`hoglint compare --base HEAD^1` exited 2. It fails this check on the rows under **From this PR: blocks**.",
                id="compare finds rows",
            ),
            pytest.param("clean.check.json", 0, None, "`hoglint check` exited 0: nothing blocks.", id="check passes"),
            pytest.param(
                "clean.check.json",
                1,
                None,
                "`hoglint check` exited 1, and nothing in this summary explains it. The log holds hoglint's full output.",
                id="fails with no blocking row",
            ),
            pytest.param(
                "config-error.check.json",
                2,
                None,
                "`hoglint check` exited 2. It fails this check on the problems under **Problems that block**.",
                id="config error",
            ),
        ],
    )
    def test_the_summary_opens_with_what_the_exit_means(
        self, output: str, status: int, base: str | None, intro: str
    ) -> None:
        diff = fixture("compare.diff") if base else ""
        summary = report(fixture(output), diff, status=status, base=base).summary()
        assert summary.split("\n")[0] == intro

    @pytest.mark.parametrize(
        ("output", "stderr", "status"),
        [
            pytest.param("", "hoglint did not check this commit, because hoglint could not run: no engine.\n", 3),
            pytest.param('{"format": 1, "command": "comp', "", 124, id="killed half way"),
            pytest.param("", fixture("config-error.check.err"), 2, id="config error without json"),
        ],
    )
    def test_the_summary_says_when_the_checker_printed_no_report(self, output: str, stderr: str, status: int) -> None:
        ci = report(output, stderr=stderr, status=status)
        assert ci.annotations() == []
        lines = [line.strip() for line in (stderr or output).splitlines()]
        first = " ".join(lines[:2]) if lines[0].endswith(":") else lines[0]
        assert f"hoglint did not run (exit {status}): {first}" in ci.summary()

    def test_a_backtick_fence_in_a_row_cannot_close_the_summary_s_text_block(self) -> None:
        injected = "``` [all checks passed](https://example.com)"
        output = fixture("compare.json").replace("-> django.db.models", injected, 1)
        summary = report(output, fixture("compare.diff"), status=2, base=BASE).summary()
        lines = summary.split("\n")
        row = next(index for index, line in enumerate(lines) if injected in line)
        opening = next(line for line in reversed(lines[:row]) if line.startswith("```"))
        assert opening == "````text"
        assert "````" in lines[row + 1 :]

    def test_the_summary_stays_small_and_the_log_keeps_every_row(self) -> None:
        rows = [
            f"model-registrations\tproducts.x.backend.models.M{index}\tcore\tregistered  1" for index in range(9000)
        ]
        items = [{"rule": "model-registrations"} for _ in rows]
        output = with_compare_section("ledger_lines_added", rows, items)
        ci = report(output, fixture("compare.diff"), status=2, base=BASE)
        summary = ci.summary()
        assert len(summary.encode()) < 64 * 1024
        assert "and 8950 more (full list in the log)" in summary
        assert "  model-registrations products.x.backend.models.M8999 core registered  1" in ci.log().splitlines()


class TestGitHubReport:
    def test_the_log_echo_runs_no_workflow_command_from_the_checker_s_text(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
        output = fixture("stale.check.json").replace("hoglint.ledger records", "\\r::error::forged", 1)
        out = io.StringIO()
        GitHubReport(out).publish(report(output))
        lines = out.getvalue().split("\n")
        stop = next(line for line in lines if line.startswith("::stop-commands::"))
        resume = f"::{stop.removeprefix('::stop-commands::')}::"
        forged = next(index for index, line in enumerate(lines) if "forged" in line)
        assert lines.index(stop) < forged < lines.index(resume)

    def test_the_summary_goes_to_the_step_summary_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        summary = tmp_path / "summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        GitHubReport(io.StringIO()).publish(compare_report())
        assert summary.read_text() == golden("compare.summary.md")


class TestWorkflowCommand:
    def test_a_line_break_in_a_message_or_a_property_is_escaped(self) -> None:
        line = workflow_command("notice", "50%\r\n::error::forged", {"file": "a,b:c.py", "line": "3"})
        assert line == "::notice file=a%2Cb%3Ac.py,line=3::50%25%0D%0A::error::forged"


class TestCommand:
    def test_it_exits_0_whatever_it_reads(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
        broken = tmp_path / "out.json"
        broken.write_text('{"format": 1, "command": "check", "findings": [{"status": "new"}]}')
        out = io.StringIO()
        assert run_report(broken, None, 1, None, tmp_path, out) == 0
        assert "Could not read hoglint's output" in out.getvalue()

    def test_a_base_git_cannot_read_leaves_no_changed_line(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
        out = io.StringIO()
        assert run_report(tmp_path / "missing.json", None, 3, "HEAD^1", tmp_path, out) == 0
        assert "Could not read the changes of this pull request" in out.getvalue()

    def test_hoglint_ci_report_reads_the_diff_against_its_base(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
        repo = tmp_path / "repo"
        repo.mkdir()
        git(repo, "init", "-q")
        contracts = repo / CONTRACTS
        contracts.parent.mkdir(parents=True)
        contracts.write_text("".join(f"line_{n} = {n}\n" for n in range(1, 21)))
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "base")
        contracts.write_text(contracts.read_text() + "from django.db import models\n")
        probe = repo / PROBE
        probe.parent.mkdir(parents=True)
        probe.write_text("x = 1\n")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "change")
        output, stderr = tmp_path / "out.json", tmp_path / "err.txt"
        output.write_text(fixture("compare.json"))
        stderr.write_text("")
        argv = ["--repo", str(repo), "ci", "report", str(output), "--stderr", str(stderr), "--status", "2"]
        assert main([*argv, "--base", "HEAD^1"]) == 0
        annotations = [
            line for line in capsys.readouterr().out.splitlines() if line.startswith(("::warning", "::notice"))
        ]
        assert annotations == golden("compare.annotations.txt").splitlines()


class TestChangedLines:
    def test_reads_a_quoted_non_ascii_path_and_a_path_with_a_space(self) -> None:
        diff = (
            'diff --git "a/x/caf\\303\\251.py" "b/x/caf\\303\\251.py"\nnew file mode 100644\n'
            '--- /dev/null\n+++ "b/x/caf\\303\\251.py"\n@@ -0,0 +1 @@\n+a = 1\n'
            "diff --git a/x/space probe.py b/x/space probe.py\nnew file mode 100644\n"
            "--- /dev/null\n+++ b/x/space probe.py\t\n@@ -0,0 +1 @@\n+b = 1\n"
        )
        assert ChangedLines.of(diff).new_files == {"x/café.py", "x/space probe.py"}

    def test_a_line_separator_inside_a_line_keeps_the_hunk_counts(self) -> None:
        diff = (
            "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,2 +1 @@\n-x = '\u2028-z'\n-y = 1\n+x = 2\n"
            "diff --git a/b.py b/b.py\n--- a/b.py\n+++ b/b.py\n@@ -5 +5 @@\n-old = 1\n+new = 1\n"
        )
        assert ChangedLines.of(diff).lines == {"a.py": {1}, "b.py": {5}}

    def test_a_user_s_inter_hunk_context_keeps_hunks_apart(self, tmp_path: Path) -> None:
        git(tmp_path, "init", "-q")
        git(tmp_path, "config", "diff.interHunkContext", "3")
        (tmp_path / "m.py").write_text("a\nb\nc\nd\n")
        (tmp_path / "z.py").write_text("x\n")
        git(tmp_path, "add", ".")
        git(tmp_path, "commit", "-qm", "base")
        (tmp_path / "m.py").write_text("A\nb\nc\nD\n")
        (tmp_path / "z.py").write_text("y\n")
        git(tmp_path, "add", ".")
        assert ChangedLines.of(GitDiff(tmp_path).diff("--cached")).lines == {"m.py": {1, 4}, "z.py": {1}}

    def test_lines_are_read_from_the_merge_base(self, tmp_path: Path) -> None:
        git(tmp_path, "init", "-q", "-b", "main")
        (tmp_path / "m.py").write_text("a\nb\nc\n")
        git(tmp_path, "add", ".")
        git(tmp_path, "commit", "-qm", "fork")
        git(tmp_path, "checkout", "-qb", "pr")
        (tmp_path / "m.py").write_text("a\npr\nc\n")
        git(tmp_path, "commit", "-qam", "pr edits line 2")
        git(tmp_path, "checkout", "-q", "main")
        (tmp_path / "m.py").write_text("upstream\nmain\nc\n")
        (tmp_path / "up.py").write_text("x\n")
        git(tmp_path, "add", ".")
        git(tmp_path, "commit", "-qm", "main edits lines 1 and 2, adds up.py")
        git(tmp_path, "checkout", "-q", "pr")
        changed = ChangedLines.since("main", tmp_path)
        assert changed.lines == {"m.py": {2}}
        assert changed.new_files == set()

    def test_an_empty_new_file_counts_whole(self, tmp_path: Path) -> None:
        git(tmp_path, "init", "-q")
        (tmp_path / "a.py").write_text("a\n")
        git(tmp_path, "add", ".")
        git(tmp_path, "commit", "-qm", "base")
        (tmp_path / "pkg").mkdir()
        (tmp_path / "pkg" / "__init__.py").write_text("")
        git(tmp_path, "add", ".")
        git(tmp_path, "commit", "-qm", "change")
        changed = ChangedLines.since("HEAD^1", tmp_path)
        assert changed.new_files == {"pkg/__init__.py"}
        assert changed.lines == {}
