"""`hoglint hook warm` and `hoglint hook pre-push` on a small repository with real git and the
native engine: the warm lock, the stored lookup, the wait, the deadline, the exit codes and the
outcome objects (`hoglint help json`)."""

from __future__ import annotations

import os
import sys
import json
import time
import shutil
import signal
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

import pytest

from hoglint import hook

from rules.test_compare import (
    CONFIG,
    FILES,
    RUNNING_VERSION,
    compare_env,
    git_in,
    installed_engine,
    lock_pinning,
    needs_extractor,
    stub_install,
    write_files,
)

ROOT = Path(__file__).resolve().parents[2]
JSON_PAGE = ROOT / "hoglint" / "pages" / "json.md"

WARM_KEYS = {
    "format",
    "command",
    "merge_base",
    "engine",
    "outcome",
    "reason",
    "exit_code",
    "base_engine",
    "warm_exit",
    "base_seconds",
    "head",
    "head_outcome",
    "head_reason",
    "head_seconds",
    "duration_seconds",
}
PRE_PUSH_KEYS = {
    "format",
    "command",
    "head",
    "upstream",
    "merge_base",
    "outcome",
    "reason",
    "exit_code",
    "waited_seconds",
    "head_waited_seconds",
    "total_seconds",
    "compare",
}
# The checkout of the base a scan of the base makes; the warm makes it only when the store lacks
# the summary.
BASE_CHECKOUT = "worktree add"


class Repo:
    """A repository with `main` (the upstream) and a checked-out branch `work` one commit ahead,
    its own cache, and a git on PATH that can hold still (`gate`)."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.path = root / "repo"
        self.cache = root / "cache"
        self.tools = root / "tools"
        self.gate_dir = root / "gate"
        self.temp = root / "tmp"
        self.log = root / "git.log"
        for directory in (self.tools, self.gate_dir, self.temp):
            directory.mkdir(parents=True)
        write_files(self.path, FILES)
        git_in(self.path, "init", "-q", "-b", "main")
        assert self.hoglint("check", "--write-ledger", "--record-growth").returncode == 0
        git_in(self.path, "add", "-A")
        git_in(self.path, "commit", "-qm", "base")
        git_in(self.path, "checkout", "-qb", "work")
        self.commit("products/billing/extra.py", "def extra():\n    return 1\n")
        real_git = shutil.which("git")
        assert real_git is not None
        # Runs git, logs the call, and when its arguments hold GATE_MATCH, marks `reached` and
        # waits for `open` before it returns; the first GATE_SKIP such calls pass.
        (self.tools / "git").write_text(
            "#!/bin/sh\n"
            f'echo "$*" >> "{self.log}"\n'
            f'"{real_git}" "$@"\n'
            "status=$?\n"
            'if [ -n "$GATE_MATCH" ]; then\n'
            '  case "$*" in *"$GATE_MATCH"*)\n'
            f'    seen=$(( $(cat "{self.gate_dir}/seen" 2>/dev/null || echo 0) + 1 ))\n'
            f'    echo "$seen" > "{self.gate_dir}/seen"\n'
            '    if [ "$seen" -gt "${GATE_SKIP:-0}" ]; then\n'
            f'      : > "{self.gate_dir}/reached"\n'
            f'      while [ ! -e "{self.gate_dir}/open" ]; do sleep 0.05; done\n'
            "    fi;;\n"
            "  esac\n"
            "fi\n"
            "exit $status\n"
        )
        (self.tools / "git").chmod(0o755)

    def commit(self, path: str, text: str) -> str:
        (self.path / path).parent.mkdir(parents=True, exist_ok=True)
        (self.path / path).write_text(text)
        git_in(self.path, "add", "-A")
        git_in(self.path, "commit", "-qm", path)
        return git_in(self.path, "rev-parse", "HEAD").strip()

    def env(self, gate: str = "", extra: dict[str, str] | None = None, gate_skip: int = 0) -> dict[str, str]:
        env = {
            **os.environ,
            "PYTHONPATH": str(ROOT),
            "XDG_CACHE_HOME": str(self.cache),
            "PATH": f"{self.tools}{os.pathsep}{os.environ['PATH']}",
            "TMPDIR": str(self.temp),
            "GATE_MATCH": gate,
            "GATE_SKIP": str(gate_skip),
        }
        return {**env, **(extra or {})}

    def command(self, *args: str) -> list[str]:
        return [sys.executable, "-m", "hoglint", "--repo", str(self.path), *args]

    def hoglint(
        self, *args: str, gate: str = "", env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            self.command(*args),
            capture_output=True,
            text=True,
            env=self.env(gate, env),
            cwd=self.root,
            check=False,
            timeout=300,
        )

    def warm(self, out: str, *args: str, gate: str = "", env: dict[str, str] | None = None) -> tuple[int, dict]:
        done = self.hoglint(
            "hook", "warm", "--upstream", "main", "--json-out", str(self.root / out), *args, gate=gate, env=env
        )
        return done.returncode, json.loads((self.root / out).read_text())

    def pre_push(
        self, out: str, head: str = "work", *args: str, gate: str = "", env: dict[str, str] | None = None
    ) -> tuple[subprocess.CompletedProcess[str], dict]:
        done = self.hoglint(
            "hook",
            "pre-push",
            "--head",
            head,
            "--upstream",
            "main",
            "--json-out",
            str(self.root / out),
            *args,
            gate=gate,
            env=env,
        )
        return done, json.loads((self.root / out).read_text())

    def start(
        self, *args: str, gate: str = "", gate_skip: int = 0, stderr: Path | None = None
    ) -> subprocess.Popen[bytes]:
        """A hook command in its own session, so a test can end it and all it started."""
        return subprocess.Popen(
            self.command(*args),
            env=self.env(gate, gate_skip=gate_skip),
            cwd=self.root,
            stdout=subprocess.DEVNULL,
            stderr=stderr.open("wb") if stderr is not None else subprocess.DEVNULL,
            start_new_session=True,
        )

    def wait_for(self, done: Callable[[], bool], seconds: float = 120) -> None:
        until = time.monotonic() + seconds
        while not done():
            assert time.monotonic() < until, "timed out"
            time.sleep(0.05)

    def reached(self) -> bool:
        return (self.gate_dir / "reached").exists()

    def open_gate(self) -> None:
        (self.gate_dir / "open").touch()

    def git_calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def no_checkout_left(self) -> None:
        assert git_in(self.path, "worktree", "list", "--porcelain").count("worktree ") == 1
        assert not list((self.path / ".git" / "worktrees").glob("*"))


class PinnedBase:
    """A repository whose `main` pins hoglint 0.1.0, which a stub installs with `main` as its
    `__main__.py` (`stub_install`), and a checked-out branch `work` one commit ahead that pins the
    version of the installed engine that runs the hooks."""

    def __init__(self, root: Path, main: str | None = None) -> None:
        self.root = root
        self.path = root / "repo"
        self.temp = root / "tmp"
        self.temp.mkdir()
        self.site = installed_engine(root)
        install = stub_install(root, self.site, silent=False, main=main)
        config = CONFIG + f"\n[engine]\ninstall = '{install}'\n"
        write_files(self.path, {**FILES, "uv.lock": lock_pinning(None), "hoglint.toml": config})
        git_in(self.path, "init", "-q", "-b", "main")
        assert self.hoglint("check", "--write-ledger", "--record-growth").returncode == 0
        (self.path / "uv.lock").write_text(lock_pinning("0.1.0"))
        git_in(self.path, "add", "-A")
        git_in(self.path, "commit", "-qm", "base")
        git_in(self.path, "checkout", "-qb", "work")
        (self.path / "uv.lock").write_text(lock_pinning(RUNNING_VERSION))
        (self.path / "products/billing/extra.py").write_text("def extra():\n    return 1\n")
        git_in(self.path, "add", "-A")
        git_in(self.path, "commit", "-qm", "work")

    def hoglint(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "hoglint", "--repo", str(self.path), *args],
            capture_output=True,
            text=True,
            env=compare_env(self.root, self.temp, package_root=self.site),
            cwd=self.root,
            check=False,
            timeout=300,
        )

    def outcome(self, name: str) -> dict:
        return json.loads((self.root / name).read_text())


def live_in_group(group: int) -> list[int]:
    """The processes of a process group that have not ended (a zombie has ended)."""
    live = []
    for stat in Path("/proc").glob("[0-9]*/stat"):
        with suppress(OSError):
            fields = stat.read_text().rsplit(")", 1)[1].split()
            if fields[0] != "Z" and int(fields[2]) == group:
                live.append(int(stat.parent.name))
    return live


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[Repo]:
    made = Repo(tmp_path)
    yield made
    # A warm's child runs in a session of its own, which `ended` does not reach: a test that fails
    # while the gate holds one lets it go on and end.
    made.open_gate()


@contextmanager
def ended(process: subprocess.Popen[bytes]) -> Iterator[subprocess.Popen[bytes]]:
    """Ends the process's session when the test leaves, whatever it left running."""
    try:
        yield process
    finally:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()


@needs_extractor
def test_concurrent_warms_one_scans_the_other_runs_elsewhere(repo: Repo) -> None:
    with ended(
        repo.start("hook", "warm", "--upstream", "main", "--json-out", str(repo.root / "a.json"), gate=BASE_CHECKOUT)
    ) as first:
        repo.wait_for(repo.reached)
        code, second = repo.warm("b.json")
        assert (code, second["outcome"], second["warm_exit"]) == (0, "running-elsewhere", None)
        repo.open_gate()
        assert first.wait(120) == 0
    outcome = json.loads((repo.root / "a.json").read_text())
    assert (outcome["outcome"], outcome["warm_exit"]) == ("warmed", 0)


@needs_extractor
def test_a_warm_killed_with_sigkill_leaves_no_lock_that_blocks_the_next(repo: Repo) -> None:
    with ended(repo.start("hook", "warm", "--upstream", "main", gate=BASE_CHECKOUT)) as first:
        repo.wait_for(repo.reached)
        os.kill(first.pid, signal.SIGKILL)
        assert first.wait(30) == -signal.SIGKILL
        # Its child lives on; the lock went with the warm, which the kernel releases.
        repo.open_gate()
        code, second = repo.warm("b.json")
        assert (code, second["outcome"]) in ((0, "warmed"), (0, "stored"))


@needs_extractor
def test_a_stored_merge_base_makes_the_next_warm_stored_with_no_scan(repo: Repo) -> None:
    assert repo.warm("a.json")[1]["outcome"] == "warmed"
    repo.log.unlink()
    code, outcome = repo.warm("b.json")
    assert (code, outcome["outcome"], outcome["warm_exit"]) == (0, "stored", 0)
    assert not [call for call in repo.git_calls() if BASE_CHECKOUT in call]


@needs_extractor
def test_after_a_warm_pre_push_reads_both_summaries_from_the_store(repo: Repo) -> None:
    head = git_in(repo.path, "rev-parse", "HEAD").strip()
    code, warmed = repo.warm("w.json")
    assert (code, warmed["outcome"], warmed["head"], warmed["head_outcome"]) == (0, "warmed", head, "warmed")
    repo.log.unlink()
    done, outcome = repo.pre_push("p.json")
    assert done.returncode == 0, done.stdout + done.stderr
    assert (outcome["compare"]["base"]["from_store"], outcome["compare"]["head"]["from_store"]) == (True, True)
    assert not [call for call in repo.git_calls() if BASE_CHECKOUT in call]
    # A pushed commit whose run inputs are the merge base's reads both summaries from the store.
    git_in(repo.path, "checkout", "-q", "main")
    git_in(repo.path, "checkout", "-qb", "docs")
    docs = repo.commit("NOTES.md", "notes\n")
    done, outcome = repo.pre_push("d.json", docs)
    assert done.returncode == 0, done.stdout + done.stderr
    assert (outcome["compare"]["base"]["from_store"], outcome["compare"]["head"]["from_store"]) == (True, True)


@needs_extractor
def test_a_pre_push_that_starts_while_a_warm_runs_waits_then_reads_the_store(repo: Repo) -> None:
    errors = repo.root / "pre-push.err"
    with ended(repo.start("hook", "warm", "--upstream", "main", gate=BASE_CHECKOUT)) as warm:
        repo.wait_for(repo.reached)
        args = ("hook", "pre-push", "--head", "work", "--upstream", "main", "--json-out", str(repo.root / "p.json"))
        with ended(repo.start(*args, stderr=errors)) as push:
            repo.wait_for(lambda: b"waiting up to 60 seconds" in errors.read_bytes())
            time.sleep(0.5)
            assert push.poll() is None
            repo.open_gate()
            assert warm.wait(120) == 0
            assert push.wait(120) == 0, errors.read_text()
    outcome = json.loads((repo.root / "p.json").read_text())
    assert outcome["outcome"] == "pass"
    assert outcome["waited_seconds"] > 0.5
    assert outcome["compare"]["base"]["from_store"] is True
    assert outcome["total_seconds"] >= outcome["waited_seconds"]


def head_gate(repo: Repo) -> tuple[str, str]:
    """HEAD's commit, and the git call only `warm-head` of it makes, first in each of its two
    children: the lookup, which runs before a slot is taken, then the scan, while the warm holds
    the head's lock and a slot. A gate that skips one such call holds the scan."""
    head = git_in(repo.path, "rev-parse", "HEAD").strip()
    return head, f"{head}^{{commit}}"


@needs_extractor
def test_a_warm_whose_head_moved_is_superseded_and_stores_no_head(repo: Repo) -> None:
    """A commit lands while the warm stores the merge base. The warm's head is no longer HEAD, so
    it scans nothing of it: the warm of the new commit stores the new head."""
    first, first_scan = head_gate(repo)
    out = repo.root / "w.json"
    with ended(repo.start("hook", "warm", "--upstream", "main", "--json-out", str(out), gate=BASE_CHECKOUT)) as warm:
        repo.wait_for(repo.reached)
        second = repo.commit("products/billing/more.py", "def more():\n    return 2\n")
        repo.open_gate()
        assert warm.wait(120) == 0
    outcome = json.loads(out.read_text())
    assert (outcome["outcome"], outcome["head"], outcome["head_outcome"]) == ("warmed", first, "superseded")
    assert second[:12] in outcome["head_reason"]
    assert not [call for call in repo.git_calls() if first_scan in call]
    done, pushed = repo.pre_push("p.json", first)
    assert done.returncode == 0, done.stdout + done.stderr
    assert pushed["compare"]["head"]["from_store"] is False


@needs_extractor
def test_a_second_warm_of_the_same_head_runs_elsewhere(repo: Repo) -> None:
    _, scan = head_gate(repo)
    out = repo.root / "a.json"
    with ended(repo.start("hook", "warm", "--upstream", "main", "--json-out", str(out), gate=scan)) as first:
        repo.wait_for(repo.reached)
        code, second = repo.warm("b.json")
        assert (code, second["outcome"], second["head_outcome"]) == (0, "stored", "running-elsewhere")
        repo.open_gate()
        assert first.wait(120) == 0
    outcome = json.loads(out.read_text())
    assert (outcome["outcome"], outcome["head_outcome"]) == ("warmed", "warmed")


@needs_extractor
def test_a_head_warm_waits_for_a_free_slot_and_never_runs_a_third_scan(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two warms that scan hold two slots: a third warm waits for one until its deadline, then
    gives up without starting its scan. Two is the cap per machine."""
    assert repo.warm("w.json")[1]["head_outcome"] == "warmed"
    repo.commit("products/billing/more.py", "def more():\n    return 2\n")
    head, scan = head_gate(repo)
    monkeypatch.setenv("XDG_CACHE_HOME", str(repo.cache))
    slots = [hook.WarmLock.slot(number) for number in range(2)]
    assert all(slot.take() for slot in slots)
    try:
        code, outcome = repo.warm("held.json", "--deadline", "5")
    finally:
        for slot in slots:
            slot.release()
    assert (code, outcome["outcome"], outcome["head"], outcome["head_outcome"]) == (3, "stored", head, "timeout")
    assert "no head scan slot came free within 5 seconds" in outcome["head_reason"]
    assert outcome["head_seconds"] >= 5
    # The lookup ran, the scan did not.
    assert len([call for call in repo.git_calls() if scan in call]) == 1
    code, outcome = repo.warm("free.json")
    assert (code, outcome["head_outcome"]) == (0, "warmed")


@needs_extractor
def test_a_warm_of_a_stored_head_takes_no_scan_slot(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    """A head the store holds, as after a full pre-commit check, is looked up without a slot: with
    both slots held by other warms' scans, the warm still ends at once and holds no push. It also
    unlinks the head locks of old commits that no other process holds."""
    assert repo.warm("w.json")[1]["head_outcome"] == "warmed"
    monkeypatch.setenv("XDG_CACHE_HOME", str(repo.cache))
    slots = [hook.WarmLock.slot(number) for number in range(2)]
    assert all(slot.take() for slot in slots)
    # Head locks of old commits: the warm unlinks the one it can take, and keeps the one another
    # process holds and the slots.
    old, held = hook.WarmLock.of_head("a" * 40, "engine"), hook.WarmLock.of_head("b" * 40, "engine")
    assert held.take()
    os.close(old.open())
    two_days_ago = time.time() - 2 * 86400
    for lock in (old, held, *slots):
        os.utime(lock.path, (two_days_ago, two_days_ago))
    try:
        code, outcome = repo.warm("held.json", "--deadline", "5")
    finally:
        held.release()
        for slot in slots:
            slot.release()
    assert (code, outcome["head_outcome"]) == (0, "stored")
    assert outcome["head_seconds"] < 5
    assert (old.path.exists(), held.path.exists(), all(slot.path.exists() for slot in slots)) == (False, True, True)


@needs_extractor
@pytest.mark.parametrize(
    ("warm_scan", "own_scan", "scan_ran", "waits"),
    [
        # The warm's rest, 5 s less the time its scan has run, is shorter than a scan of its own.
        (5.0, 100.0, 0.0, True),
        # 3 s is longer than a scan of its own, but the warm's scan has run more than 1 s of it.
        (3.0, 2.0, 1.5, True),
        # The warm's rest is longer: the push runs the head itself, at once.
        (200.0, 1.0, 0.0, False),
        # No record to estimate from: the push runs the head at once.
        (None, None, 0.0, False),
    ],
)
def test_a_pre_push_waits_for_the_warm_of_its_head_only_when_it_ends_before_a_scan_of_its_own(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    warm_scan: float | None,
    own_scan: float | None,
    scan_ran: float,
    waits: bool,
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(repo.cache))
    for name, took in ((hook.WARM_HEAD_SCAN, warm_scan), (hook.PUSH_HEAD_SCAN, own_scan)):
        if took is not None:
            hook.record_seconds(name, took)
    head, scan = head_gate(repo)
    errors = repo.root / "pre-push.err"
    with ended(repo.start("hook", "warm", "--upstream", "main", gate=scan, gate_skip=1)) as warm:
        repo.wait_for(repo.reached)
        time.sleep(scan_ran)
        args = ("hook", "pre-push", "--head", "work", "--upstream", "main", "--json-out", str(repo.root / "p.json"))
        with ended(repo.start(*args, stderr=errors)) as push:
            if waits:
                repo.wait_for(lambda: f"for the warm of {head[:12]}".encode() in errors.read_bytes())
                time.sleep(0.5)
                assert push.poll() is None
                repo.open_gate()
            assert push.wait(120) == 0, errors.read_text()
            repo.open_gate()
            assert warm.wait(120) == 0
    outcome = json.loads((repo.root / "p.json").read_text())
    assert outcome["compare"]["head"]["from_store"] is waits
    if waits:
        assert outcome["head_waited_seconds"] > 0.5
    else:
        assert outcome["head_waited_seconds"] == 0
        assert b"for the warm of" not in errors.read_bytes()
    # The side that ran the head records how long it took; the other side's record stays.
    warm_record, own_record = hook.recorded_seconds(hook.WARM_HEAD_SCAN), hook.recorded_seconds(hook.PUSH_HEAD_SCAN)
    if waits:
        assert warm_record not in (None, warm_scan)
        assert own_record == own_scan
    else:
        assert warm_record == warm_scan
        assert own_record not in (None, own_scan)


@pytest.mark.parametrize("text", ["", "soon", "nan", "inf", "-1", "301", "1e309"])
def test_a_record_that_is_no_time_a_scan_can_take_is_no_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    """Records are read as untrusted: one that is no number, below 0 or above the warm's default
    deadline would make every push wait, or none."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    hook.record_seconds(hook.WARM_HEAD_SCAN, 12.5)
    assert hook.recorded_seconds(hook.WARM_HEAD_SCAN) == 12.5
    (hook.warm_dir() / hook.WARM_HEAD_SCAN).write_text(text)
    assert hook.recorded_seconds(hook.WARM_HEAD_SCAN) is None


@needs_extractor
def test_a_warm_that_hits_its_deadline_times_out(repo: Repo) -> None:
    started = time.monotonic()
    code, outcome = repo.warm("w.json", "--deadline", "1", gate=BASE_CHECKOUT)
    assert (code, outcome["outcome"], outcome["warm_exit"]) == (3, "timeout", 3)
    assert time.monotonic() - started < 30
    repo.no_checkout_left()
    assert not list(repo.temp.iterdir())


@needs_extractor
def test_a_pre_push_that_hits_its_deadline_removes_its_base_checkout(repo: Repo) -> None:
    done, outcome = repo.pre_push("p.json", "work", "--deadline", "2", gate=BASE_CHECKOUT)
    assert done.returncode == 3, done.stdout + done.stderr
    assert (outcome["outcome"], outcome["exit_code"]) == ("could-not-run", 3)
    assert "longer than 2 seconds" in outcome["reason"]
    assert [call for call in repo.git_calls() if BASE_CHECKOUT in call]
    assert "hoglint did not judge work, because compare took longer than 2 seconds." in done.stderr
    repo.no_checkout_left()
    assert not list(repo.temp.iterdir())


@needs_extractor
def test_a_warm_of_a_merge_base_that_pins_another_engine_stores_what_push_reads(tmp_path: Path) -> None:
    """The branch pins a newer engine than its merge base. The warm stores the merge base's summary
    under the engine the merge base pins, which is the key push reads; a compare of the merge base
    against itself under the newer engine refuses the merge base's pin and stores nothing."""
    repo = PinnedBase(tmp_path)
    warm = repo.hoglint("hook", "warm", "--upstream", "main", "--json-out", str(tmp_path / "w.json"))
    outcome = repo.outcome("w.json")
    assert (warm.returncode, outcome["outcome"]) == (0, "warmed"), warm.stderr + outcome["reason"]
    assert outcome["base_engine"] not in (None, outcome["engine"])
    push = repo.hoglint(
        "hook", "pre-push", "--head", "work", "--upstream", "main", "--json-out", str(tmp_path / "p.json")
    )
    compared = repo.outcome("p.json")["compare"]
    assert push.returncode == 0, push.stdout + push.stderr
    assert compared["base"]["from_store"] is True
    again = repo.hoglint("hook", "warm", "--upstream", "main", "--json-out", str(tmp_path / "again.json"))
    assert (again.returncode, repo.outcome("again.json")["outcome"]) == (0, "stored")


# The `hoglint/__main__.py` of a pinned engine that never says its id, as an install that hangs.
ID_HANGS_MAIN = """\
import sys
import time

if "engine-id" in sys.argv:
    time.sleep(300)
from hoglint.cli import entry

sys.exit(entry())
"""


@needs_extractor
def test_the_warm_deadline_covers_the_lookup_of_the_pinned_engine(tmp_path: Path) -> None:
    """Finding the summary's key asks the merge base's pinned engine for its id, which may install
    it first. A lookup that hangs is stopped at the deadline, and the lock goes with the warm."""
    repo = PinnedBase(tmp_path, ID_HANGS_MAIN)
    started = time.monotonic()
    warm = repo.hoglint("hook", "warm", "--upstream", "main", "--deadline", "3", "--json-out", str(tmp_path / "w.json"))
    took = time.monotonic() - started
    outcome = repo.outcome("w.json")
    assert (warm.returncode, outcome["outcome"]) == (3, "timeout"), warm.stderr
    assert took < 3 + hook.KILL_AFTER + 10, took
    assert not list(repo.temp.iterdir())


# The `hoglint/__main__.py` of a pinned engine whose scan hangs: it starts a process that ignores
# TERM, as an installer or a scan it started might, ignores TERM itself, and writes its process
# group and that process's pid to `held`.
HUNG_MAIN = """\
import os
import sys
import time
import signal
import subprocess
from pathlib import Path

if "scan" in sys.argv:
    left = subprocess.Popen(["sh", "-c", "trap '' TERM; exec sleep 300"])
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    Path({held!r}).write_text(f"{{os.getpgid(0)}} {{left.pid}}")
    time.sleep(300)
    sys.exit(0)
from hoglint.cli import entry

sys.exit(entry())
"""


@needs_extractor
@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="reads process groups from /proc")
def test_the_deadline_stops_every_process_the_compare_started(tmp_path: Path) -> None:
    """TERM at the deadline goes to compare's whole process group, and KILL to what is left of it:
    a pinned base engine that hangs, and a process it started, outlive neither."""
    held = tmp_path / "held"
    repo = PinnedBase(tmp_path, HUNG_MAIN.format(held=str(held)))
    left = 0
    try:
        args = ("--head", "work", "--upstream", "main", "--deadline", "10", "--json-out", str(tmp_path / "p.json"))
        done = repo.hoglint("hook", "pre-push", *args)
        assert done.returncode == 3, done.stdout + done.stderr
        assert "longer than 10 seconds" in repo.outcome("p.json")["reason"]
        group, left = (int(word) for word in held.read_text().split())
        until = time.monotonic() + 5
        while left in live_in_group(group) and time.monotonic() < until:
            time.sleep(0.1)
        assert left not in live_in_group(group)
        assert group != os.getpgid(0)
        assert live_in_group(group) == []
    finally:
        if left:
            with suppress(ProcessLookupError):
                os.kill(left, signal.SIGKILL)


@needs_extractor
@pytest.mark.parametrize(
    ("change", "env", "code", "outcome"),
    [
        (("products/billing/more.py", "def more():\n    return 2\n"), {}, 0, "pass"),
        (("products/alerts/new.py", "from products.billing.logic import charge\n"), {}, 1, "block"),
        (("hoglint.toml", "schema = 1\n[rules.x]\nprimitive = 'nope'\n"), {}, 2, "block"),
        (
            ("products/billing/more.py", "def more():\n    return 2\n"),
            {"CARGO_TARGET_DIR": "/no/such/target", "HOGLINT_NATIVE_DIR": "/no/such/target/python"},
            3,
            "could-not-run",
        ),
    ],
)
def test_pre_push_passes_compare_exits_through(
    repo: Repo, change: tuple[str, str], env: dict[str, str], code: int, outcome: str
) -> None:
    """Compare's 0, 1 and 2 are the hook's; its 3 is hoglint that did not judge the commit, here with no
    native module to load."""
    head = repo.commit(*change)
    done, written = repo.pre_push("p.json", head, env=env)
    assert done.returncode == code, done.stdout + done.stderr
    assert (written["outcome"], written["exit_code"], written["compare"]["exit_code"]) == (outcome, code, code)
    if code in (1, 2):
        assert f"does not pass (compare exit {code})" in done.stderr
    if code == 3:
        assert "hoglint did not judge" in done.stderr


@needs_extractor
def test_pre_push_without_a_merge_base_could_not_run(repo: Repo) -> None:
    git_in(repo.path, "checkout", "-q", "--orphan", "alone")
    git_in(repo.path, "commit", "-qm", "alone")
    done, outcome = repo.pre_push("p.json", "alone")
    assert done.returncode == 3
    assert (outcome["outcome"], outcome["merge_base"], outcome["compare"]) == ("could-not-run", None, None)
    assert "Fetch the upstream" in done.stderr
    code, warmed = repo.warm("w.json")
    assert (code, warmed["outcome"]) == (0, "no-merge-base")


@needs_extractor
def test_both_commands_without_git_on_path_exit_3_with_their_outcome(repo: Repo) -> None:
    """git that cannot start is hoglint that could not run: exit 3 and an outcome object, never
    the exit 1 of an escaped exception, which a pre-push hook reads as a blocking finding."""
    no_git = {"PATH": str(repo.root / "no-git")}
    (repo.root / "no-git").mkdir()
    done, outcome = repo.pre_push("p.json", env=no_git)
    assert done.returncode == 3, done.stderr
    assert (outcome["outcome"], outcome["exit_code"]) == ("could-not-run", 3)
    assert "FileNotFoundError" in outcome["reason"]
    assert "hoglint did not judge work, because hoglint could not run" in done.stderr
    code, warmed = repo.warm("w.json", env=no_git)
    assert (code, warmed["outcome"], warmed["exit_code"]) == (3, "could-not-run", 3)
    assert "FileNotFoundError" in warmed["reason"]


@needs_extractor
def test_both_commands_leave_a_foreign_git_index_file_unchanged(repo: Repo) -> None:
    foreign = repo.root / "hook-index"
    shutil.copyfile(repo.path / ".git" / "index", foreign)
    before, own = foreign.read_bytes(), (repo.path / ".git" / "index").read_bytes()
    hook_env = {"GIT_INDEX_FILE": str(foreign)}
    assert repo.warm("w.json", env=hook_env)[1]["outcome"] == "warmed"
    repo.commit("products/billing/more.py", "def more():\n    return 2\n")
    own = (repo.path / ".git" / "index").read_bytes()
    shutil.rmtree(repo.cache)
    done, outcome = repo.pre_push("p.json", env=hook_env)
    assert done.returncode == 0, done.stdout + done.stderr
    assert outcome["compare"]["base"]["from_store"] is False
    assert foreign.read_bytes() == before
    assert (repo.path / ".git" / "index").read_bytes() == own
    assert git_in(repo.path, "status", "--porcelain") == ""


@needs_extractor
def test_background_returns_at_once_with_no_output_and_warms(repo: Repo) -> None:
    out = repo.root / "w.json"
    started = time.monotonic()
    done = repo.hoglint("hook", "warm", "--upstream", "main", "--background", "--json-out", str(out))
    took = time.monotonic() - started
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    assert took < 1.0, took
    repo.wait_for(lambda: out.exists() and out.stat().st_size > 0)
    repo.wait_for(lambda: json.loads(out.read_text() or "{}").get("outcome") is not None)
    assert json.loads(out.read_text())["outcome"] == "warmed"


def test_hook_warm_is_not_supported_without_posix(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(hook, "posix", lambda: False)
    assert hook.main(["hook", "warm", "--upstream", "main"]) == 3
    assert "not supported" in capsys.readouterr().err


@needs_extractor
def test_the_outcome_objects_hold_the_documented_keys(repo: Repo) -> None:
    """The contract of `hoglint help json`: each key of both objects, and no other."""
    code, warm = repo.warm("w.json")
    assert code == 0
    done, push = repo.pre_push("p.json")
    assert done.returncode == 0
    assert set(warm) == WARM_KEYS
    assert set(push) == PRE_PUSH_KEYS
    assert (warm["format"], warm["command"], push["format"], push["command"]) == (2, "hook warm", 2, "hook pre-push")
    assert push["compare"]["command"] == "compare"
    page = JSON_PAGE.read_text()
    section = page[page.index("## `hook warm --json-out`") :]
    for key in WARM_KEYS | PRE_PUSH_KEYS:
        assert f"| `{key}` |" in section, key


def test_is_hook_reads_past_the_global_options() -> None:
    assert hook.is_hook(["hook", "warm"])
    assert hook.is_hook(["--repo", "x", "hook", "pre-push"])
    assert hook.is_hook(["--repo=x", "--engine", "native", "hook"])
    assert not hook.is_hook(["compare", "--base", "hook"])
    assert not hook.is_hook([])


@pytest.mark.parametrize("value", ["inf", "1e309", "nan", "0", "-1", "soon"])
def test_a_deadline_is_a_finite_number_above_0(value: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        hook.hook_parser().parse_args(["hook", "pre-push", "--head", "x", "--upstream", "y", "--deadline", value])
    assert exited.value.code == 2
    assert "a finite number of seconds above 0" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        hook.hook_parser().parse_args(["hook", "warm", "--upstream", "y", "--deadline", value])


@pytest.mark.parametrize("value", ["inf", "1e309", "nan", "-1"])
def test_a_wait_is_a_finite_number_of_0_or_more(value: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        hook.hook_parser().parse_args(["hook", "pre-push", "--head", "x", "--upstream", "y", "--wait", value])
    assert exited.value.code == 2
    assert "a finite number of seconds, 0 or more" in capsys.readouterr().err


def test_finite_deadlines_and_waits_parse() -> None:
    args = hook.hook_parser().parse_args(
        ["hook", "pre-push", "--head", "x", "--upstream", "y", "--deadline", "1.5", "--wait", "0"]
    )
    assert (args.deadline, args.wait) == (1.5, 0.0)
