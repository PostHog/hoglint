"""The parts that `check` and `compare` share between their text and their JSON (`--json`).

`hoglint help json` describes the contract and its formats. A report builds it from the
same rows and problems its text prints, and holds every row: the text's cuts do not apply.
`Section` is one titled list of rows of compare's report, as text rows and as data.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

# The version of the JSON contract of `check --json` and `compare --json`. It moves when a key
# changes meaning or goes away; a new key does not move it.
FORMAT = 1
# The full report of the line scope, `check --index --lines --json`. After a quick check, the counts
# off the staged lines are null. 4, because the compact line report had 2 and has 3: one number
# names one set of keys, so a reader of both can tell them apart.
LINE_SCOPE_FORMAT = 4
# The compact line report omits keys that full-report readers require. 3: after a quick check,
# the counts off the staged lines are null.
LINE_REPORT_FORMAT = 3
# The verdict word of each exit code.
VERDICTS = {0: "pass", 1: "fail", 2: "undecided", 3: "not-judged"}


def dumps(data: dict[str, Any]) -> str:
    """One JSON object, keys sorted, so the same run prints the same bytes."""
    return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def ways_json(ways: tuple[tuple[str, str], ...] | list[tuple[str, str]]) -> list[dict[str, str]]:
    return [{"safety": safety, "text": text} for safety, text in ways]


def unjudged_json(command: str, kind: str, problems: list[str], code: int, headline: str) -> dict[str, Any]:
    """The object of a run that judged nothing, such as one whose config cannot be read: the keys
    of the command's report, empty, and one problem of `kind` per problem."""
    rows = [
        {
            "kind": kind,
            "title": problem,
            "blocking": code != 3,
            "rows": [],
            "items": [],
            "why": "",
            "ways": [],
            "explain": None,
            "notes": [],
        }
        for problem in problems
    ]
    check: dict[str, Any] = {
        "format": FORMAT,
        "command": "check",
        "exit_code": code,
        "verdict": VERDICTS[code],
        "headline": headline,
        "findings": [],
        "unknowns": [],
        "advisory_unknowns": [],
        "attribution": None,
        "problems": rows,
        "rules": {},
        "levels": {},
        "counts": dict.fromkeys(("new", "advisory", "moved", "accepted", "old_unknowns", "advisory_unknowns"), 0),
        "notes": [],
        "lines": None,
    }
    if command != "compare":
        return check
    return {
        "format": FORMAT,
        "command": "compare",
        "exit_code": code,
        "verdict": VERDICTS[code],
        "headline": headline,
        "base": {"reference": "", "failure": "", "source": "", "from_store": None, "note": "", "growth_skipped": ""},
        "head": {"source": "", "from_store": None},
        "sections": {},
        "counts": {},
        "review_required": False,
        "review": [],
        "check": check,
    }


@dataclass(frozen=True, slots=True)
class Section:
    """One titled list of rows of compare's report. `key` names it in the JSON; `rows` are the
    text rows, and `data` makes the same rows as data, only for the JSON: a text view of a large
    change makes none. `fails`: its rows fail the change; `review`: a
    person reviews them. `tail` prints under the rows. `cut`: the short view shows the first rows
    only. `hide_empty`: the full view leaves it out when it has no row."""

    key: str
    title: str
    rows: list[str]
    data: Callable[[], list[dict[str, Any]]]
    fails: bool = False
    review: bool = False
    tail: tuple[str, ...] = ()
    cut: bool = True
    hide_empty: bool = False

    def lines(self, shown: int | None = None, more: str = "") -> list[str]:
        """The title with its count, the rows (the first `shown` and a count of the rest when
        the section is cut), then the tail."""
        out = [f"{self.title} ({len(self.rows)})"]
        rows = self.rows[:shown] if shown is not None and self.cut else self.rows
        out.extend(f"  {row}" for row in rows)
        if len(rows) < len(self.rows):
            out.append(f"  and {len(self.rows) - len(rows)} more: {more}")
        out.extend(f"  {line}" for line in self.tail)
        return out

    def to_json(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "fails": self.fails,
            "review": self.review,
            "rows": self.rows,
            "items": self.data(),
        }
