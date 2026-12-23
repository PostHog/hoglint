"""The checks `bin/prove` runs at real size, on snapshots and on the replay sample. Each works on
copies it makes itself and never changes a snapshot or a sample in place."""

from __future__ import annotations

import re
import ast
import json
import shutil
import subprocess
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from hoglint.native.parity import compare_dumps, row_key, row_texts
from model_repo.test_hook_output import git

from prove.base import Check, Context, Native, Outcome, clone
from prove.hook_run import HAND_OFF, HOOK
from prove.local import build
from prove.staged import STORES_OFF, STORES_ON, HookRunner

# The tables whose rows are grouped (by rule, or by edge kind) in the row diff against the base.
GROUPED_TABLES = ("findings", "incomplete", "edges")


class Engine:
    """One side of a real-size comparison: an engine root and its native copy."""

    def __init__(self, label: str, root: Path, native: Native) -> None:
        self.label = label
        self.root = root
        self.native = native


class BaseBuild:
    """An export of the base rev, built into its own target directory."""

    def __init__(self, rev: str, target: Path) -> None:
        self.rev = rev
        self.target = target

    def run(self, context: Context) -> Engine:
        root = context.scratch / "base"
        root.mkdir(parents=True)
        archive = subprocess.Popen(["git", "-C", str(context.root), "archive", self.rev], stdout=subprocess.PIPE)
        subprocess.run(["tar", "-x", "-C", str(root)], stdin=archive.stdout, check=True)
        if archive.wait() != 0:
            raise RuntimeError(f"git archive {self.rev} failed")
        log = context.log("base-build")
        binary = build(root, log, context.env("base-build", {"CARGO_TARGET_DIR": str(self.target)}))
        if binary is None:
            raise RuntimeError(f"bin/build of {self.rev} failed: {log}")
        return Engine(f"base {self.rev}", root, Native.copy(binary, context.scratch / "native" / "base"))


class Snapshot:
    """A copy of a snapshot that reads its own root config and preset, with the files `--lay` names
    laid over it (the same files for both engines)."""

    def __init__(self, source: Path, name: str, lays: dict[str, Path]) -> None:
        self.source = source
        self.name = name
        self.lays = lays

    def laid_copy(self, context: Context, label: str) -> Path:
        copy = context.scratch / "snapshots" / f"{self.name}-{label}"
        clone(self.source, copy)
        for path, local in self.lays.items():
            shutil.copyfile(local, copy / path)
        return copy


class RealDumps:
    """Dumps of one engine over one snapshot copy, with the Python given for real-size runs."""

    def __init__(self, context: Context, python: Path, log: Path) -> None:
        self.context = context
        self.python = python
        self.log = log

    def dump(self, engine: Engine, repo: Path, label: str) -> Path:
        out = self.context.scratch / "dumps" / label
        work = self.context.scratch / "dumps" / f"work-{label}"
        argv = [str(self.python), "-m", "hoglint.native.parity", "dump"]
        argv += ["--repo", str(repo), "--out", str(out), "--work", str(work)]
        env = self.context.env(f"dump-{label}", {**engine.native.env(), "PYTHONPATH": str(engine.root)})
        code = self.context.run(self.log, argv, env, cwd=engine.root)
        shutil.rmtree(work, ignore_errors=True)
        if code != 0:
            raise RuntimeError(f"the {label} dump failed: {self.log}")
        return out


class MovedRows:
    """The rows of a table that came and went between two dumps, as multisets, grouped by the
    first column (a rule, or an edge kind). Rows are counted by digest, so a table of a million
    rows fits in memory; the moved rows are then written out from a second read."""

    def __init__(self, table: str, base: Path, head: Path) -> None:
        self.table = table
        self.base = base / f"{table}.jsonl"
        self.head = head / f"{table}.jsonl"
        self.balance: Counter[bytes] = Counter()
        self.counts: dict[str, Counter[str]] = {"base": Counter(), "head": Counter()}

    def count(self) -> None:
        for side, path, sign in (("base", self.base, -1), ("head", self.head, 1)):
            for text in row_texts(path):
                self.balance[row_key(text)] += sign
                self.counts[side][json.loads(text)[0]] += 1
        self.balance = Counter({key: count for key, count in self.balance.items() if count})

    def write(self, out: Path) -> dict[str, Counter[str]]:
        """Writes `<table>-came.jsonl` and `<table>-went.jsonl`; returns the counts per group."""
        moved = {"came": Counter[str](), "went": Counter[str]()}
        left = Counter(self.balance)
        for word, path, sign in (("went", self.base, -1), ("came", self.head, 1)):
            with open(out / f"{self.table}-{word}.jsonl", "w") as handle:
                for text in row_texts(path):
                    key = row_key(text)
                    if left[key] * sign <= 0:
                        continue
                    left[key] -= sign
                    handle.write(text + "\n")
                    moved[word][json.loads(text)[0]] += 1
        return moved


def level_moves(base: Path, head: Path) -> list[str]:
    """Per level, the products that pass at the head and not at the base, and the other way."""
    before = json.loads((base / "levels.json").read_text())
    after = json.loads((head / "levels.json").read_text())
    lines = []
    for level in sorted(set(before) | set(after)):
        passing_before = set(before.get(level, [[], []])[0])
        passing_after = set(after.get(level, [[], []])[0])
        gained, lost = sorted(passing_after - passing_before), sorted(passing_before - passing_after)
        if gained or lost:
            lines.append(f"level {level}: gains {gained}, loses {lost}")
    return lines


class RowReport:
    """What moved from the base to the head on one snapshot, written to `out/report.txt`."""

    def __init__(self, base: Path, head: Path, out: Path) -> None:
        self.base = base
        self.head = head
        self.out = out

    def write(self) -> tuple[bool, str]:
        self.out.mkdir(parents=True, exist_ok=True)
        lines = []
        moved_total = 0
        for table in GROUPED_TABLES:
            rows = MovedRows(table, self.base, self.head)
            rows.count()
            moved = rows.write(self.out)
            lines.append(f"{table}, by {'kind' if table == 'edges' else 'rule'}: base, head, came, went")
            for group in sorted(set(rows.counts["base"]) | set(rows.counts["head"])):
                base, head = rows.counts["base"][group], rows.counts["head"][group]
                came, went = moved["came"][group], moved["went"][group]
                mark = "   <-- moves" if came or went else ""
                lines.append(f"  {group:40} {base:9} {head:9} {came:+7} {-went:+7}{mark}")
            moved_total += sum(moved["came"].values()) + sum(moved["went"].values())
        levels = level_moves(self.base, self.head)
        lines.extend(levels or ["levels: no product gains or loses a level"])
        diffs = compare_dumps(self.base, self.head)
        lines.append("ten tables:")
        lines.extend(diff.render() for diff in diffs)
        (self.out / "report.txt").write_text("\n".join(lines) + "\n")
        unequal = [diff.name for diff in diffs if not diff.equal]
        if not unequal:
            return True, "all ten tables equal"
        return False, f"{moved_total} rows moved, {len(levels)} levels moved; tables differ: {', '.join(unequal)}"


class RealSize(Check):
    """One snapshot: the head (and the base, when one is given) dumped and compared row by row."""

    def __init__(self, snapshot: Snapshot, python: Path, head: Engine, base: Engine | None) -> None:
        self.snapshot = snapshot
        self.python = python
        self.head = head
        self.base = base
        self.name = f"real size {snapshot.name}"

    def run(self, context: Context) -> list[Outcome]:
        log = context.log(f"real-{self.snapshot.name}")
        dumps = RealDumps(context, self.python, log)
        head_tree = self.snapshot.laid_copy(context, self.head.label.split()[0])
        head = dumps.dump(self.head, head_tree, f"{self.snapshot.name}-head")
        outcomes = []
        if self.base is not None:
            base_tree = self.snapshot.laid_copy(context, self.base.label.split()[0])
            base = dumps.dump(self.base, base_tree, f"{self.snapshot.name}-base")
            shutil.rmtree(base_tree)
            out = context.logs / f"real-{self.snapshot.name}"
            passed, line = RowReport(base, head, out).write()
            outcomes.append(Outcome(f"{self.name}: {self.base.label} vs head", passed, f"{line} ({out})"))
            shutil.rmtree(base)
        shutil.rmtree(head)
        shutil.rmtree(head_tree)
        return outcomes


def recent_sources(repo: Path) -> list[str]:
    """Up to 50 Python sources the snapshot's recent commits added or changed, newest first,
    outside test code: files a developer edits, which the check reads. A file outside the analyzed
    scope would leave nothing for a partial link to do."""
    done = subprocess.run(
        ["git", "-C", str(repo), "log", "-n", "200", "--format=", "--name-only", "--diff-filter=AM", "--", "*.py"],
        capture_output=True,
        text=True,
        check=True,
    )
    found: list[str] = []
    for path in done.stdout.splitlines():
        if len(found) == 50:
            break
        if not path or path in found or path.endswith("__init__.py") or "test" in path:
            continue
        if (repo / path).is_file():
            found.append(path)
    return found


def module_of(path: str) -> str:
    return path.removesuffix(".py").replace("/", ".")


def comment(repo: Path, paths: list[str]) -> None:
    with open(repo / paths[0], "a") as handle:
        handle.write("\n# a comment that bin/prove adds\n")


def public_name(repo: Path, paths: list[str]) -> None:
    """A new public name: its module's interface changes, so the readers of the module link again."""
    with open(repo / paths[1], "a") as handle:
        handle.write("\n\ndef hoglint_prove_probe() -> int:\n    return 1\n")


def new_module(repo: Path, paths: list[str]) -> None:
    """A new file that uses the new name: the listing changes."""
    module = module_of(paths[1])
    probe = repo / Path(paths[2]).parent / "hoglint_prove_probe.py"
    probe.write_text(f"import {module}\n\n\nPROBE = {module}.hoglint_prove_probe()\n")


def imported_function(repo: Path, paths: list[str]) -> tuple[str, str]:
    """A public top-level function of one of `paths` that 1 to 20 other files import by name."""
    for path in paths:
        module = module_of(path)
        tree = ast.parse((repo / path).read_text())
        names = [node.name for node in tree.body if isinstance(node, ast.FunctionDef) and not node.name.startswith("_")]
        done = subprocess.run(
            ["git", "-C", str(repo), "grep", "-l", "-F", f"from {module} import", "--", "*.py"],
            capture_output=True,
            text=True,
            check=False,
        )
        importers = [(repo / file).read_text() for file in done.stdout.splitlines()]
        for name in names:
            readers = [text for text in importers if re.search(rf"\b{name}\b", text)]
            if 1 <= len(readers) <= 20:
                return path, name
    raise RuntimeError(f"no public function of {len(paths)} recent sources is imported by 1 to 20 files")


def renamed_export(repo: Path, paths: list[str]) -> None:
    """A function that other files import goes away: their bindings change, so the partial link
    must link them again although the commit does not stage them."""
    path, name = imported_function(repo, paths[3:])
    file = repo / path
    file.write_text(file.read_text().replace(f"def {name}(", f"def {name}_renamed_by_prove(", 1))


# Small edits, staged one after another on top of the first run's tree.
PARTIAL_EDITS: dict[str, Callable[[Path, list[str]], None]] = {
    "a comment": comment,
    "a new public name": public_name,
    "a new module": new_module,
    "a renamed export": renamed_export,
}


class RealPartial(Check):
    """Partial equals cold on one snapshot, the head only. A first run of the commit hook builds
    the index and stores its root. Then each edit of `PARTIAL_EDITS` is staged on top of the one
    before and checked twice: by a quick check's hand-off with the oracle on, which links from the
    first run's root, and by the hook with the answer stores off, on a copy of the first run's
    stores. The hand-off must link from the root, the oracle must find no graph difference, and
    the exit, the output and the JSON must equal the cold run's."""

    def __init__(self, snapshot: Snapshot, python: Path, head: Engine) -> None:
        self.snapshot = snapshot
        self.python = python
        self.head = head
        self.name = f"partial equals cold {snapshot.name}"

    def run(self, context: Context) -> list[Outcome]:
        log = context.log(f"partial-{self.snapshot.name}")
        root = self.head.root
        runner = HookRunner(context, self.python, root, "real", log, {"PYTHONPATH": f"{root}:{root / 'tests'}"})
        repo = self.snapshot.laid_copy(context, "partial")
        work = context.scratch / f"partial-{self.snapshot.name}"
        try:
            return [self.check(repo, work, runner, log)]
        finally:
            shutil.rmtree(repo, ignore_errors=True)
            shutil.rmtree(work, ignore_errors=True)

    def check(self, repo: Path, work: Path, runner: HookRunner, log: Path) -> Outcome:
        # The hook reads the git index, so laid files count only once committed.
        git(repo, "add", "-A")
        if subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--quiet"], check=False).returncode:
            git(repo, "commit", "-qm", "the laid files")
        paths = recent_sources(repo)
        if len(paths) < 4:
            raise RuntimeError(f"the last 200 commits of the snapshot change {len(paths)} Python sources outside tests")
        stores = work / "first-run" / "cache"
        stores.mkdir(parents=True)
        first = runner.run(repo, "first-run", HOOK, stores, STORES_ON)
        if not first.mode().startswith("first-run"):
            raise RuntimeError(f"the first check took {first.mode()}, not a first run, see {log}")
        cold_stores = work / "cold" / "cache"
        clone(stores, cold_stores)
        wrong = []
        linked = []
        for name, edit in PARTIAL_EDITS.items():
            edit(repo, paths)
            git(repo, "add", "-A")
            label = name.replace(" ", "-")
            cold = runner.run(repo, f"{label}-cold", HOOK, cold_stores, STORES_OFF)
            hand_off = runner.run(repo, f"{label}-hand-off", HAND_OFF, stores, STORES_ON)
            problem = hand_off.root_link()
            if problem:
                wrong.append(f"{name}: {problem}")
            elif hand_off.verdict() != cold.verdict():
                wrong.append(f"{name}: exit, output or JSON differ from the cold run")
            else:
                reader = hand_off.readers[0]
                linked.append(f"{name} {reader['changed_sources']} changed, {reader['dirty']} linked")
        if wrong:
            return Outcome(self.name, False, "; ".join(wrong) + f" (see {log})")
        return Outcome(self.name, True, f"{len(PARTIAL_EDITS)} hand-offs from the root equal cold: {'; '.join(linked)}")


# The verdict words each replay mode gives a pair that passes.
GOOD_WORDS = {"today": ("EQUAL", "MEMO"), "traces": ("HELD",)}
COUNTS = re.compile(r"truth (\d+) predicted (\d+)")


class ReplayRun(Check):
    """The replay sample in one mode, each tree with its own config and the files `--lay` names laid
    over it. Prints the pairs that are not EQUAL (today) or not HELD (the certificate); the
    certificate's truth and predicted counts are written to the log directory and compared with a
    stored file."""

    def __init__(self, sample: Path, python: Path, mode: str, stored: Path | None, lays: dict[str, Path]) -> None:
        self.sample = sample
        self.python = python
        self.mode = mode
        self.stored = stored
        self.lays = lays
        self.name = f"replay {mode}"

    def pair_files(self) -> list[Path]:
        return sorted(self.sample.glob("pairs-*.tsv"))

    def pair_names(self) -> set[str]:
        names = set()
        for path in self.pair_files():
            names.update(line.split("\t")[0] for line in path.read_text().splitlines() if line.strip())
        return names

    def run(self, context: Context) -> list[Outcome]:
        log = context.log(f"replay-{self.mode}")
        repo = context.scratch / f"replay-{self.mode}" / "repo"
        clone(self.sample / "repo", repo)
        argv = [str(self.python), "-m", "hoglint.native.replay", "pairs", "--repo", str(repo)]
        for path in self.pair_files():
            argv += ["--pairs", str(path)]
        argv += ["--work", str(repo.parent / "work"), "--mode", self.mode]
        for path, local in self.lays.items():
            argv += ["--lay", f"{path}={local}"]
        env = context.env(f"replay-{self.mode}", {"PYTHONPATH": str(context.root)})
        code = context.run(log, argv, env)
        shutil.rmtree(repo.parent, ignore_errors=True)
        statuses, counts = self.read(log)
        bad = sorted(f"{name} {word}" for name, word in statuses.items() if word not in GOOD_WORDS[self.mode])
        line = f"{len(statuses)} pairs, {len(statuses) - len(bad)} {'/'.join(GOOD_WORDS[self.mode])}"
        if bad:
            line += f"; not: {', '.join(bad)}"
        if self.mode == "traces":
            line += self.compare_counts(context, counts)
        return [Outcome(self.name, code == 0 and not bad and bool(statuses), line)]

    def read(self, log: Path) -> tuple[dict[str, str], dict[str, tuple[int, int]]]:
        """Each pair's verdict word and (truth, predicted) counts, from the replay's pair lines."""
        names = self.pair_names()
        statuses: dict[str, str] = {}
        counts: dict[str, tuple[int, int]] = {}
        for text in log.read_text(errors="replace").splitlines():
            parts = text.split("  ")
            if len(parts) < 2 or parts[0] not in names:
                continue
            statuses[parts[0]] = parts[1]
            found = COUNTS.search(text)
            if found:
                counts[parts[0]] = (int(found.group(1)), int(found.group(2)))
        return statuses, counts

    def compare_counts(self, context: Context, counts: dict[str, tuple[int, int]]) -> str:
        written = context.logs / "replay-counts.tsv"
        written.write_text("".join(f"{name}\t{t}\t{p}\n" for name, (t, p) in sorted(counts.items())))
        if self.stored is None:
            return f"; counts in {written} (no stored file to compare)"
        stored = {}
        for text in self.stored.read_text().splitlines():
            name, truth, predicted = text.split("\t")
            stored[name] = (int(truth), int(predicted))
        changed = [
            f"{name} {stored.get(name)} -> {counts.get(name)}"
            for name in sorted(set(stored) | set(counts))
            if stored.get(name) != counts.get(name)
        ]
        if not changed:
            return "; truth and predicted counts as stored"
        with open(context.log(f"replay-{self.mode}"), "a") as handle:
            handle.write("counts changed against the stored file:\n" + "\n".join(changed) + "\n")
        return f"; counts changed in {len(changed)} pairs: {'; '.join(changed)}"
