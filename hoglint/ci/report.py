"""`hoglint ci report`: a CI step's verdict as annotations, a step summary and a readable log.

The CI step runs `hoglint compare --base <rev> --json` on a pull request, else `hoglint check
--json`, and hands this command the JSON object from stdout, its stderr and its exit code.
`hoglint help json` describes the object. The checker's own exit decides the step, so this command
always exits 0.

A row belongs to the pull request only when its place is a line the pull request adds or edits, so
the command reads the diff against `--base` at zero context. Each new finding or new unknown on
such a line that blocks becomes a warning annotation with the rule's why and ways out; one whose
`blocking` is false (off the staged lines of `check --lines`, an extractor unknown) becomes a
notice with the same words. Each advisory row
on such a line (a finding or an unknown of an advisory rule) becomes a notice with the rule's ways
out, because an advisory rule never blocks. The check lists every advisory row of the repo, so only
the ones on changed lines are shown.

The step summary opens with the problems that block and have no row, such as a stale ledger line
or a failed base scan, each with its fix. It then splits what the pull request adds into what
blocks, what only reports and what a person reviews, and lists the rows on other lines, which
block as well, and the new rows that do not block in this run. It ends with the count of advisory rows. When the checker printed no JSON (it could
not run, or the step's timeout killed it), the summary shows the first line it wrote on stderr.
"""

from __future__ import annotations

import os
import re
import json
import secrets
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

from hoglint.ci.github import workflow_command
from hoglint.output import FORMAT, LINE_SCOPE_FORMAT
from hoglint.rules.page import SAFETY_LABELS

HUNK = re.compile(r"^@@ -\d+(?:,(?P<old>\d+))? \+(?P<start>\d+)(?:,(?P<new>\d+))? @@")
OCTAL = re.compile(r"[0-7]{3}")

# The causes of an unknown that the change under check added. An extractor unknown never blocks,
# because the fault is in Hoglint, but it is shown so that no miss is silent. An inherited unknown
# came before the change.
CHANGE_CAUSES = ("introduced", "ambiguous")
EXTRACTOR_CAUSE = "extractor"

# compare's sections whose rows the check also lists as unknowns, so the summary shows them once,
# as rows on or off the changed lines.
SECTIONS_SHOWN_AS_ROWS = ("incomplete_introduced", "incomplete_ambiguous")
# compare's sections that never block and still ask for a person's eyes, next to the ones compare
# marks for review: new ledger lines, new group edges (the visible record of a new coupling) and
# files that stop being watched.
REVIEW_SECTIONS = ("ledger_lines_added", "new_group_edges", "unwatched_files")

# The CI step summary holds at most 1 MiB, so a long section shows its first rows and a count.
SUMMARY_ROWS = 50
PROBLEMS_HEADING = "**Problems that block**"
BLOCKS_HEADING = "**From this PR: blocks**"
OTHERS_HEADING = "**Not on lines this PR changes**"
QUIET_HEADING = "**New rows that do not block in this run**"
# What an advisory row says when its rule has no ways out in the policy.
NO_WAYS_ADVICE = "CI records it. `hoglint explain {rule}` says what it reports."


def way_line(way: dict[str, str]) -> str:
    label = SAFETY_LABELS.get(way["safety"], "fix")
    return f"{label}: {way['text']}"


@dataclass(frozen=True)
class Row:
    """A new finding, an advisory row or an unknown. `cause` is empty for a finding. A row without
    a path or without a line has no place on a changed line. `blocking` is the JSON's own word:
    with `check --lines`, a new finding off the staged lines does not block."""

    rule: str
    message: str
    path: str | None
    line: int | None
    blocking: bool
    module: str | None = None
    owners: tuple[str, ...] = ()
    cause: str = ""
    kind: str = ""
    key: str = ""

    @staticmethod
    def of_finding(finding: dict[str, Any]) -> Row:
        return Row(
            rule=finding["rule"],
            message=finding["message"],
            path=finding.get("path"),
            line=finding.get("line"),
            blocking=finding["blocking"],
            module=finding.get("module"),
            owners=tuple(finding.get("owners") or ()),
        )

    @staticmethod
    def of_unknown(unknown: dict[str, Any]) -> Row:
        return Row(
            rule=unknown["rule"],
            message=unknown["reason"],
            path=unknown.get("path"),
            line=unknown.get("line"),
            blocking=unknown["blocking"],
            cause=unknown["cause"],
            kind=unknown.get("kind", ""),
            key=unknown.get("key", ""),
        )

    def place(self) -> str:
        if self.path is None:
            return self.module or "(no line)"
        return f"{self.path}:{self.line}" if self.line else self.path

    def lines(self) -> list[str]:
        """The row as the text view of `check` prints it."""
        if self.cause:
            return [f"{self.rule} [{self.cause}, {self.kind}] {self.place()}: {self.message}"]
        owners = f"  [{', '.join(self.owners)}]" if self.owners else ""
        return [f"{self.rule}: {self.message}", f"  at {self.place()}{owners}"]


def module_files(module: str) -> list[str]:
    path = module.replace(".", "/")
    return [f"{path}.py", f"{path}/__init__.py"]


def unquote(quoted: str) -> str:
    """A path as git quotes it in a diff header: in double quotes, with C escapes and octal bytes."""
    body = quoted[1:-1]
    out = bytearray()
    escapes = {"a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, '"': 34, "\\": 92}
    index = 0
    while index < len(body):
        char = body[index]
        if char != "\\":
            out.extend(char.encode())
            index += 1
            continue
        octal = OCTAL.match(body, index + 1)
        if octal:
            out.append(int(octal.group(), 8))
            index += 4
            continue
        out.append(escapes.get(body[index + 1], ord(body[index + 1])))
        index += 2
    return out.decode(errors="replace")


def diff_path(header: str, prefix: str = "b/") -> str | None:
    """The path of a `---` or `+++` header line, without its prefix. None for `/dev/null`. git ends
    the line with a tab when the path holds a space."""
    header = header.removesuffix("\t")
    if header == "/dev/null":
        return None
    if header.startswith('"') and header.endswith('"'):
        header = unquote(header)
    return header.removeprefix(prefix)


@dataclass
class ChangedLines:
    """The lines a diff at zero context adds or edits, per file. A new file counts whole. `new_files`
    also names the files the caller knows are new, because an empty new file has no `+++` line."""

    lines: dict[str, set[int]] = field(default_factory=dict)
    new_files: set[str] = field(default_factory=set)

    @staticmethod
    def of(diff: str, added: list[str] | None = None) -> ChangedLines:
        changed = ChangedLines(new_files=set(added or []))
        path: str | None = None
        is_new = False
        old_left = new_left = 0
        # git ends each diff line with `\n` alone. `splitlines` also splits on separators such as
        # U+2028 inside a line, which would throw off the hunk counts.
        for line in diff.split("\n"):
            # Inside a hunk every line is content, even one that looks like a header.
            if old_left or new_left:
                if line.startswith("-"):
                    old_left -= 1
                elif line.startswith("+"):
                    new_left -= 1
                continue
            hunk = HUNK.match(line)
            if line.startswith("diff --git "):
                path, is_new = None, False
            elif line.startswith("new file mode"):
                is_new = True
            elif line.startswith("+++ "):
                path = diff_path(line[4:])
                if path is not None and is_new:
                    changed.new_files.add(path)
            elif hunk and path is not None:
                start = int(hunk["start"])
                count = int(hunk["new"]) if hunk["new"] is not None else 1
                changed.lines.setdefault(path, set()).update(range(start, start + count))
                old_left = int(hunk["old"]) if hunk["old"] is not None else 1
                new_left = count
        return changed

    @staticmethod
    def since(base: str, repo: Path) -> ChangedLines:
        """The lines HEAD adds or edits since it forked from `base`, in the repo at `repo`. The diff
        starts at the merge base, as `hoglint compare --base` does, so a change made only upstream
        is not counted and a line both sides edited still is."""
        git = GitDiff(repo)
        fork = git.merge_base(base)
        return ChangedLines.of(git.diff(fork, "HEAD"), git.names("--diff-filter=A", fork, "HEAD"))

    def covers(self, row: Row) -> bool:
        """A whole-module finding sits on a changed line only when its module's file is new."""
        if row.path is None:
            return row.module is not None and any(path in self.new_files for path in module_files(row.module))
        if row.path in self.new_files:
            return True
        return row.line is not None and row.line in self.lines.get(row.path, set())


class GitDiff:
    """The git calls that find the lines a pull request changes."""

    # Fixed path prefixes and zero context, whatever the user's git config says.
    DIFF_FLAGS = (
        "-U0",
        "--inter-hunk-context=0",
        "-M",
        "--no-color",
        "--no-ext-diff",
        "--src-prefix=a/",
        "--dst-prefix=b/",
    )

    def __init__(self, repo: Path) -> None:
        self.repo = repo

    def run(self, *args: str) -> str:
        return subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, text=True, check=True).stdout

    def merge_base(self, base: str) -> str:
        """The commit HEAD forked from `base`, or `base` itself when they share none, the same
        fallback `hoglint compare` takes."""
        try:
            return self.run("merge-base", base, "HEAD").strip()
        except subprocess.CalledProcessError:
            return self.run("rev-parse", base).strip()

    def names(self, *args: str) -> list[str]:
        return [name for name in self.run("diff", "--name-only", "-z", *args).split("\0") if name]

    def diff(self, *args: str) -> str:
        return self.run("-c", "core.quotePath=false", "diff", *self.DIFF_FLAGS, *args)


def annotation(level: str, row: Row, title: str, message: str) -> str:
    properties = {"file": row.path or ""}
    if row.line:
        properties["line"] = str(row.line)
    properties["title"] = title
    return workflow_command(level, message, properties)


def guidance(why: str, ways: list[dict[str, str]], explain: str | None) -> list[str]:
    """The why and the ways out, as the text view prints them under a row or a problem."""
    out = [f"  why: {why}"] if why else []
    out += [f"  {way_line(way)}" for way in ways]
    if explain:
        out.append(f"  see: {explain}")
    return out


def more_rows(total: int) -> list[str]:
    """The line that counts the rows a summary section leaves out; the log holds them all."""
    return [f"and {total - SUMMARY_ROWS} more (full list in the log)"] if total > SUMMARY_ROWS else []


def first_rows(rows: list[str]) -> list[str]:
    return [*rows[:SUMMARY_ROWS], *more_rows(len(rows))]


def fenced(lines: list[str]) -> list[str]:
    """A text block. Hoglint echoes string literals from the code it reads, so the fence is longer
    than any backtick run in the lines, and no line can close it early."""
    longest = max((len(run) for line in lines for run in re.findall(r"`+", line)), default=0)
    fence = "`" * max(3, longest + 1)
    return [f"{fence}text", *lines, fence]


def read_json(output: str) -> dict[str, Any] | None:
    """The checker's object, or None when stdout holds none: it could not run, or the timeout
    killed it half way."""
    try:
        data = json.loads(output)
    except ValueError:
        return None
    return data if isinstance(data, dict) and data.get("format") in (FORMAT, LINE_SCOPE_FORMAT) else None


class CiReport:
    """The rows on changed lines become annotations, and the summary lists every row."""

    def __init__(self, output: str, stderr: str, status: int, changed: ChangedLines, base: str | None = None) -> None:
        self.output = output
        self.stderr = stderr
        self.status = status
        self.changed = changed
        self.base = base
        self.data = read_json(output)
        self.compare = self.data if self.data is not None and self.data.get("command") == "compare" else None
        self.check: dict[str, Any] = (self.compare["check"] if self.compare else self.data) or {}
        self.guidance_by_key = self.index_unknown_guidance()

    def index_unknown_guidance(self) -> dict[str, list[str]]:
        """The why and the ways out of the problem that lists each unknown, by the unknown's key.
        Built once, because a run can hold thousands of unknowns. The first problem wins."""
        index: dict[str, list[str]] = {}
        for problem in self.check.get("problems", []):
            if problem["kind"] != "unknowns":
                continue
            lines = guidance(problem["why"], problem["ways"], problem["explain"])
            for item in problem["items"]:
                if isinstance(item, dict) and "key" in item:
                    index.setdefault(item["key"], lines)
        return index

    def is_report(self) -> bool:
        return self.data is not None

    def rule_info(self, rule: str) -> dict[str, Any]:
        return self.check.get("rules", {}).get(rule, {})

    def is_advisory(self, rule: str) -> bool:
        return bool(self.rule_info(rule).get("advisory"))

    def rows(self) -> list[Row]:
        """The new findings, and the unknowns a change can own or that Hoglint caused. An advisory
        rule's rows have the status `advisory`, never `new`."""
        findings = [Row.of_finding(finding) for finding in self.check.get("findings", []) if finding["status"] == "new"]
        unknowns = [
            Row.of_unknown(unknown)
            for unknown in self.check.get("unknowns", [])
            if unknown["cause"] in (*CHANGE_CAUSES, EXTRACTOR_CAUSE)
        ]
        return [*findings, *unknowns]

    def advisory_rows(self) -> list[Row]:
        """The advisory rules' findings and unknowns. Neither ever blocks."""
        findings = [
            Row.of_finding(finding) for finding in self.check.get("findings", []) if finding["status"] == "advisory"
        ]
        unknowns = [Row.of_unknown(unknown) for unknown in self.check.get("advisory_unknowns", [])]
        return [*findings, *unknowns]

    def advisory_count(self) -> str:
        """The advisory rows of the repo, with the advisory unknowns when there are any."""
        counts = self.check.get("counts", {})
        unknowns = counts.get("advisory_unknowns", 0)
        return f"{counts.get('advisory', 0)}" + (f", and {unknowns} advisory unknowns" if unknowns else "")

    def own_rows(self) -> list[Row]:
        """The rows that block, on the lines this pull request changes."""
        return [row for row in self.rows() if row.blocking and self.changed.covers(row)]

    def other_rows(self) -> list[Row]:
        """The rows that block, on other lines."""
        return [row for row in self.rows() if row.blocking and not self.changed.covers(row)]

    def quiet_rows(self) -> list[Row]:
        """The rows that do not block in this run, wherever they are: a new finding off the staged
        lines of `check --lines`, an extractor unknown, every row when the checker exits 3."""
        return [row for row in self.rows() if not row.blocking]

    def own_advisory_rows(self) -> list[Row]:
        return [row for row in self.advisory_rows() if self.changed.covers(row)]

    def unknown_guidance(self, row: Row) -> list[str]:
        """The why and the ways out of the problem that lists this unknown."""
        return self.guidance_by_key.get(row.key, [f"  see: hoglint explain {row.rule}"])

    def row_guidance(self, row: Row) -> list[str]:
        if row.cause:
            return self.unknown_guidance(row)
        info = self.rule_info(row.rule)
        return guidance(info.get("why", ""), info.get("ways", []), info.get("explain"))

    def advice(self, row: Row) -> list[str]:
        """What to do about an advisory row, which never blocks: its rule's ways out, as the policy
        words them."""
        ways = self.rule_info(row.rule).get("ways", [])
        if not ways:
            return [NO_WAYS_ADVICE.format(rule=row.rule)]
        return [way_line(way) for way in ways]

    def render(self, rows: list[Row]) -> list[str]:
        """Each row with its lines; a finding rule's why and ways out once per rule."""
        out: list[str] = []
        explained: set[str] = set()
        for row in rows:
            out.extend(row.lines())
            if row.cause or row.rule not in explained:
                out.extend(self.row_guidance(row))
                explained.add(row.rule)
            else:
                out.append(f"  see: hoglint explain {row.rule}")
        return out

    def render_advisory(self, rows: list[Row]) -> list[str]:
        """Each advisory row with its lines; its rule's ways out once per rule."""
        out: list[str] = []
        advised: set[str] = set()
        for row in rows:
            out.extend(row.lines())
            if row.rule not in advised:
                out.extend(f"  {line}" for line in self.advice(row))
                advised.add(row.rule)
            else:
                out.append(f"  see: hoglint explain {row.rule}")
        return out

    def advice_lines(self, row: Row) -> list[str]:
        return [line.strip() for line in self.row_guidance(row) if not line.strip().startswith("see: ")]

    def annotations(self) -> list[str]:
        # A blocking row carries the rule's why and ways out, because the diff is where the author reads it.
        out = [
            annotation("warning", row, f"hoglint {row.rule}", "\n".join([row.message, *self.advice_lines(row)]))
            for row in self.own_rows()
        ]
        for row in self.quiet_rows():
            if self.changed.covers(row):
                message = "\n".join([f"{row.message}. Does not block in this run.", *self.advice_lines(row)])
                out.append(annotation("notice", row, f"hoglint {row.rule}", message))
        for row in self.own_advisory_rows():
            message = "\n".join([f"{row.message}. Does not block.", *self.advice(row)])
            out.append(annotation("notice", row, f"hoglint {row.rule} (advisory)", message))
        return out

    def sections(self) -> list[tuple[str, dict[str, Any]]]:
        if self.compare is None:
            return []
        return sorted(self.compare.get("sections", {}).items())

    def section_lines(self, section: dict[str, Any], rows: list[str]) -> list[str]:
        return [f"{section['title']} ({len(rows)})", *[f"  {row}" for row in first_rows(rows)]]

    def blocking_sections(self) -> list[str]:
        out: list[str] = []
        for key, section in self.sections():
            if section["fails"] and section["rows"] and key not in SECTIONS_SHOWN_AS_ROWS:
                out += self.section_lines(section, section["rows"])
        return out

    def review_sections(self) -> list[str]:
        out: list[str] = []
        for key, section in self.sections():
            if (section["review"] or key in REVIEW_SECTIONS) and section["rows"]:
                out += self.section_lines(section, section["rows"])
        return out

    def advisory_new_findings(self) -> list[str]:
        """compare's new findings of the advisory rules. compare lists them with the rest, but
        they do not make compare fail."""
        section = (self.compare or {}).get("sections", {}).get("findings_new")
        if not section:
            return []
        rows = [
            row for row, item in zip(section["rows"], section["items"], strict=True) if self.is_advisory(item["rule"])
        ]
        return self.section_lines(section, rows) if rows else []

    def problems(self) -> list[str]:
        """The problems that block and have no row: the line that leaves every module unread, which
        the rows it causes do not name, compare's failed base scan, then each of the check's
        problems with its why and fixes, which stay when a long list of stale lines is cut.
        The unknowns' problems come back as rows."""
        failure = (self.compare or {}).get("base", {}).get("failure")
        out = self.origin() if self.status else []
        out += [f"base scan failed (blocks): {failure}"] if failure else []
        for problem in self.check.get("problems", []):
            if not problem["blocking"] or problem["kind"] == "unknowns":
                continue
            rows = [f"  {row}" for row in problem["rows"]]
            out += [problem["title"], *first_rows(rows), *guidance(problem["why"], problem["ways"], problem["explain"])]
            out += [f"  {note}" for note in problem["notes"]]
        return out

    def origin(self) -> list[str]:
        """The line that leaves the names of every module unread, as the check words it."""
        origin = self.check.get("unread_modules")
        return [origin["text"]] if origin else []

    def did_not_run(self) -> str:
        """The first line the checker wrote, and the next one when the first only opens a list, such
        as `config error:`."""
        lines = [line.strip() for line in (self.stderr or self.output).splitlines() if line.strip()]
        first = " ".join(lines[:2]) if len(lines) > 1 and lines[0].endswith(":") else (lines or ["no output"])[0]
        return f"hoglint did not run (exit {self.status}): {first}"

    def intro(self, sections: list[str]) -> str:
        """What the checker's exit means for this check, and the sections that show why it failed."""
        command = f"hoglint compare --base {self.base}" if self.base else "hoglint check"
        exited = f"`{command}` exited {self.status}"
        if self.status == 0:
            return f"{exited}: nothing blocks."
        if not self.is_report():
            return f"{exited}."
        if not sections:
            return f"{exited}, and nothing in this summary explains it. The log holds hoglint's full output."
        listed = sections[0] if len(sections) == 1 else f"{', '.join(sections[:-1])} and {sections[-1]}"
        return f"{exited}. It fails this check on {listed}."

    def summary(self) -> str:
        if not self.is_report():
            return "\n".join([self.intro([]), "", *fenced([self.did_not_run()]), ""])
        problems = self.problems()
        growth = self.blocking_sections()
        own = self.own_rows()
        others = [f"{row.rule} at {row.place()}: {row.message}" for row in self.other_rows()]
        sections = [
            *([f"the problems under {PROBLEMS_HEADING}"] if problems else []),
            *([f"the rows under {BLOCKS_HEADING}"] if growth or own else []),
            *([f"the rows under {OTHERS_HEADING}"] if others else []),
        ]
        parts = [self.intro(sections), ""]
        if problems:
            parts += [PROBLEMS_HEADING, "", *fenced(problems), ""]
        parts += [BLOCKS_HEADING, "", "hoglint blocks the rows in this section.", ""]
        if growth:
            parts += [*fenced(growth), ""]
        if own:
            rendered = [*self.render(own[:SUMMARY_ROWS]), *more_rows(len(own))]
            parts += ["Rows on the lines this PR changes:", "", *fenced(rendered), ""]
        if not growth and not own:
            parts += ["- None.", ""]
        parts += ["**From this PR: reports only**", "", "These rows never block.", ""]
        compare_advisory = self.advisory_new_findings()
        own_advisory = self.own_advisory_rows()
        if compare_advisory:
            parts += [*fenced(compare_advisory), ""]
        if own_advisory:
            rendered = [*self.render_advisory(own_advisory[:SUMMARY_ROWS]), *more_rows(len(own_advisory))]
            parts += ["Rows on the lines this PR changes:", "", *fenced(rendered), ""]
        if not compare_advisory and not own_advisory:
            parts += ["- None.", ""]
        review = self.review_sections()
        parts += ["**From this PR: for a person's review**", "", "These rows do not block by themselves.", ""]
        parts += [*fenced(review), ""] if review else ["- None.", ""]
        parts += [OTHERS_HEADING, ""]
        if others:
            parts += ["These rows block as well. Each one is reached through other files, or comes from the base.", ""]
        parts += fenced(first_rows(others)) if others else ["- None."]
        quiet = self.quiet_rows()
        if quiet:
            rendered = [*self.render(quiet[:SUMMARY_ROWS]), *more_rows(len(quiet))]
            parts += ["", QUIET_HEADING, "", "hoglint reports these rows and does not block on them in this run.", ""]
            parts += fenced(rendered)
        parts += ["", f"Advisory rows, which never block: {self.advisory_count()}.", ""]
        return "\n".join(line.replace("\t", " ") for line in parts)

    def log(self) -> str:
        """Every row the summary cuts, for the step's log. Advisory rows off the changed lines
        are counted only, because a repo can hold thousands of them."""
        if not self.is_report():
            return self.output.rstrip()
        out = [(self.compare or self.check).get("headline", "")]
        for key, value in sorted((self.compare or {}).get("base", {}).items()):
            if value:
                out.append(f"base {key}: {value}")
        out += self.origin()
        for _key, section in self.sections():
            if section["rows"]:
                out += [f"{section['title']} ({len(section['rows'])})", *[f"  {row}" for row in section["rows"]]]
        for problem in self.check.get("problems", []):
            out += [problem["title"], *[f"  {row}" for row in problem["rows"]]]
            out += guidance(problem["why"], problem["ways"], problem["explain"])
        rows = self.rows()
        if rows:
            out += [f"new findings and unknowns ({len(rows)})", *[f"  {line}" for line in self.render(rows)]]
        own_advisory = self.own_advisory_rows()
        if own_advisory:
            lines = [line for row in own_advisory for line in row.lines()]
            out += [f"advisory rows on the changed lines ({len(own_advisory)})", *[f"  {line}" for line in lines]]
        out.append(f"advisory rows in the repo: {self.advisory_count()}")
        return "\n".join(line.replace("\t", " ") for line in out)


def read_text(path: Path | None) -> str:
    return path.read_text(errors="replace") if path is not None and path.exists() else ""


class GitHubReport:
    """Writes a report the way a GitHub Actions step shows it: the log in a group, the summary to
    `$GITHUB_STEP_SUMMARY` when it is set, then the annotations."""

    def __init__(self, out: TextIO) -> None:
        self.out = out

    def print(self, text: str) -> None:
        self.out.write(text + "\n")

    def publish(self, report: CiReport) -> None:
        self.print("::group::hoglint output")
        # The log echoes the pull request's paths as they are, and a path may hold a line break
        # followed by a workflow command, so the runner reads no command until the echo ends.
        resume = secrets.token_hex(16)
        self.print(f"::stop-commands::{resume}")
        try:
            self.print(report.log())
            self.print(report.stderr.rstrip())
        finally:
            self.print(f"::{resume}::")
            self.print("::endgroup::")
        summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary_file:
            with Path(summary_file).open("a", encoding="utf-8") as summary:
                summary.write(report.summary())
        for line in report.annotations():
            self.print(line)


def run_report(output: Path, stderr: Path | None, status: int, base: str | None, repo: Path, out: TextIO) -> int:
    """Always 0: the checker's own exit decides the CI step. A diff that cannot be read leaves no row
    on a changed line; a report that cannot be read says so in one line."""
    changed = ChangedLines()
    if base:
        try:
            changed = ChangedLines.since(base, repo)
        except (OSError, subprocess.CalledProcessError) as error:
            out.write(f"Could not read the changes of this pull request ({error}).\n")
    try:
        report = CiReport(read_text(output), read_text(stderr), status, changed, base)
        GitHubReport(out).publish(report)
    except Exception as error:  # noqa: BLE001 - the report must never fail the CI step
        out.write(f"Could not read hoglint's output ({error}). hoglint's own exit decides this check.\n")
    return 0
