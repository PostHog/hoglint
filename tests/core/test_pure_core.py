"""Principle 7 of AGENTS.md: judging is a pure function of the snapshot, the config and the facts.

The modules that judge read no file, run no process, read no environment or clock and print
nothing; the shell (`hoglint/cli.py`, `hoglint/hook.py`, the stores) does that before and after,
and hands them data. Two named exceptions: the link's trace file (`src/link/trace.rs`), written only
when a trace is asked for, and its stage timers (`Instant`), which no row reads. Providers are the
known exception on the Python side: the shell opens them in `RuleInputs.capture` before judgment,
they run their own code during judgment, and they are not in this list."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from hoglint.config.loader import read_table
from hoglint.config.model import Config
from hoglint.ledger import parsed
from hoglint.rules.exceptions import ExceptionsFile

ROOT = Path(__file__).resolve().parents[2]
HOGLINT = ROOT / "hoglint"
# The Python modules that judge: rules, ledger growth and moves, hook line attribution, the watched
# sets and closures, entity selectors.
PURE_PYTHON = sorted(
    [
        *(HOGLINT / "rules").glob("*.py"),
        HOGLINT / "compare.py",
        HOGLINT / "lines.py",
        HOGLINT / "watched.py",
        HOGLINT / "closure.py",
        HOGLINT / "selectors.py",
    ]
)
PYTHON_EFFECTS = re.compile(
    r"subprocess|\bopen\(|\.read_text\(|\.read_bytes\(|\.write_text\(|\.write_bytes\(|os\.environ|getenv"
    r"|\.today\(|\.now\(|\btime\.time\(|\btime\.monotonic\(|perf_counter|\bprint\(|sys\.std(out|err|in)"
)
LINK = ROOT / "src" / "link"
TRACE = LINK / "trace.rs"
RUST_EFFECTS = re.compile(r"std::(fs|env|process|net|io)\b|SystemTime|println!|eprintln!|File::")


def effects(paths: list[Path], pattern: re.Pattern[str]) -> list[str]:
    return [
        f"{path.relative_to(ROOT)}:{number}: {line.strip()}"
        for path in paths
        for number, line in enumerate(path.read_text().splitlines(), start=1)
        if pattern.search(line)
    ]


def test_the_python_that_judges_has_no_effects() -> None:
    assert all(path.is_file() for path in PURE_PYTHON)
    found = effects(PURE_PYTHON, PYTHON_EFFECTS)
    assert found == [], "a judging module does I/O or reads the clock; do it in the shell and pass the data in"


def test_the_link_has_no_effects_but_its_trace() -> None:
    link = sorted(path for path in LINK.rglob("*.rs") if path != TRACE)
    assert link
    found = effects(link, RUST_EFFECTS)
    assert found == [], "the link does I/O; do it in the shell and pass the data in"


def test_judging_parsers_do_not_reach_the_answer_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "classification.toml"
    path.write_text("entry = []")
    monkeypatch.setattr(parsed, "table", lambda *args, **kwargs: pytest.fail("judgment reached the syntax cache"))
    assert read_table(path) == {"entry": []}
    assert not ExceptionsFile.from_text("schema = 1", Config(), "exceptions.toml").problems
