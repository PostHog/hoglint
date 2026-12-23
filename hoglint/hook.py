"""`hoglint hook warm` and `hoglint hook pre-push`: the engine's side of a repository's git hooks.

`hook warm` stores the summary of the merge base of HEAD and an upstream, then the summary of
HEAD, so that a later `compare --base <merge base> --head <commit>` reads both from the store and
scans neither. `hook pre-push` runs that compare for one pushed commit, with a deadline, after it
waits for a warm of the same merge base to end, and for a warm of the pushed commit when that warm
should end before a scan of the push's own would. Each writes one outcome object with `--json-out`.

A repository's hooks keep what is theirs: which engine runs for which commit, when to warm, which
upstream, and what to do with the outcome. `hoglint help hook` describes both commands.

This module imports no engine code at its top: `hoglint hook warm --background` must return to
git, which waits for its hooks, before Python has loaded the engine. The engine is imported only
when a command needs it (`engine_id`); a warm runs each lookup and scan in a child, `hoglint
warm-base` and `hoglint warm-head`.
"""

from __future__ import annotations

import os
import sys
import json
import math
import time
import signal
import argparse
import tempfile
import contextlib
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hoglint.file_lock import FileLock
from hoglint.ledger.errors import RepoRootError
from hoglint.ledger.listing import check_root, git_env

# The version of the outcome objects `--json-out` writes; `hoglint help json` describes them.
HOOK_FORMAT = 2
WARM_DEADLINE = 300
PRE_PUSH_DEADLINE = 120
PRE_PUSH_WAIT = 60
# Seconds from the TERM at the deadline to the KILL, so a run that hangs while it shuts down
# cannot hold its caller.
KILL_AFTER = 5
# How often a waiting pre-push tries a warm's lock, and a waiting warm the head scan slots.
POLL_SECONDS = 0.2
# The head scans that warms run at once on a machine, each holding one slot lock. Many worktrees
# that commit at once would otherwise start a scan each.
HEAD_SLOTS = 2
# A head lock no warm has touched for this long belongs to a commit no warm runs for any more: a
# warm starts right after its commit, and a pre-push of an old head makes the file again.
HEAD_LOCK_AGE = 86400
# This machine's records of a head scan's wall time, under the warm locks' directory: a warm's
# `warm-head` child that ran the head, and a pre-push's own compare that ran it. A pre-push weighs
# the first, less what a running warm already spent, against the second (`PrePush.wait_for_head`).
WARM_HEAD_SCAN = "warm-head-scan-seconds"
PUSH_HEAD_SCAN = "push-head-scan-seconds"
PASS = 0
COULD_NOT_RUN = 3
INTERRUPTED = 130

# Outcomes of `hook warm`, for the merge base and for the head.
STORED = "stored"
WARMED = "warmed"
RUNNING_ELSEWHERE = "running-elsewhere"
NO_MERGE_BASE = "no-merge-base"
SUPERSEDED = "superseded"
# What `warm-head --lookup-only` reports for a head the store lacks; never a warm's outcome.
MISSING = "missing"
TIMEOUT = "timeout"
WARM_COULD_NOT_RUN = "could-not-run"
WARM_EXITS = {
    STORED: 0,
    WARMED: 0,
    RUNNING_ELSEWHERE: 0,
    NO_MERGE_BASE: 0,
    SUPERSEDED: 0,
    TIMEOUT: 3,
    WARM_COULD_NOT_RUN: 3,
}

# Outcomes of `hook pre-push`.
PUSH_PASS = "pass"
PUSH_BLOCK = "block"
PUSH_COULD_NOT_RUN = "could-not-run"

FETCH_FIX = "Fetch the upstream, so the next push can be judged."


def posix() -> bool:
    """Whether this system has the POSIX file locks and sessions the warm needs."""
    return os.name == "posix"


class Stopped(BaseException):
    """SIGTERM to a hook command, raised in its main thread, so it stops its compare first."""


def stop(signum: int, frame: object) -> None:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise Stopped


# ── git ───────────────────────────────────────────────────────────


def merge_base(repo: Path, upstream: str, head: str) -> tuple[str, str]:
    """The merge base of `head` and `upstream`, and why there is none: no common commit, or a
    revision that names no commit here, such as an upstream that was never fetched."""
    done = subprocess.run(
        ["git", "-C", str(repo), "merge-base", upstream, head],
        capture_output=True,
        text=True,
        check=False,
        env=git_env(),
        stdin=subprocess.DEVNULL,
    )
    found = done.stdout.strip()
    if done.returncode == 0 and found:
        return found, ""
    said = done.stderr.strip().splitlines()
    detail = f" ({said[-1]})" if said else ""
    return "", f"{head} has no merge base with {upstream}{detail}"


def commit_of(repo: Path, rev: str) -> str:
    """The commit `rev` names; empty when it names none, such as HEAD on a branch with no commit."""
    done = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
        env=git_env(),
        stdin=subprocess.DEVNULL,
    )
    return done.stdout.strip() if done.returncode == 0 else ""


def repo_problem(repo: Path) -> str:
    """Why `repo` is not the top of a git working tree, which every hoglint command needs; empty
    when it is."""
    try:
        check_root(repo)
    except RepoRootError as error:
        return "; ".join(error.problems)
    return ""


def failure(error: Exception) -> str:
    """The reason of a hook command that could not run: git missing from PATH, a temporary file
    that cannot be made, a child that cannot start. It is an outcome, exit 3; escaped, it would
    exit 1, which a pre-push hook reads as a blocking finding."""
    return f"hoglint could not run: {type(error).__name__}: {error}"


def short(sha: str) -> str:
    return sha[:12]


def finite(value: str) -> float | None:
    """The number `value` names; None when it names none, or no finite one (`inf`, `1e309`,
    `nan`), which no deadline, wait or recorded time can be."""
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


# ── the warm locks and records ────────────────────────────────────


def warm_dir() -> Path:
    """The directory under hoglint's cache root that holds the warm locks and this machine's
    records of head scan times. The cache's prune never walks it."""
    from hoglint.ledger.cache import WARM_LOCKS, cache_root  # noqa: PLC0415 - kept off the --background path

    return cache_root() / WARM_LOCKS


def recorded_seconds(name: str) -> float | None:
    """A head scan time this machine recorded; None when there is none that reads as one. Anyone
    who can write the cache can write it, so it is read as untrusted: a missing file, one that is
    no number, a number below 0 or above the warm's default deadline is no record."""
    try:
        with (warm_dir() / name).open("rb") as record:
            raw = record.read(64)
    except OSError:
        return None
    number = finite(raw.decode(errors="replace").strip())
    if number is None or number < 0 or number > WARM_DEADLINE:
        return None
    return number


def poll(settled: Callable[[], bool], budget: float) -> float:
    """Sleeps `POLL_SECONDS` at a time until `settled()` holds or `budget` seconds pass by the
    clock, and returns the seconds waited. A `settled` that raises OSError counts as settled: a
    lock that cannot be read is no warm."""
    started = time.monotonic()
    until = started + budget
    while time.monotonic() < until:
        time.sleep(POLL_SECONDS)
        try:
            if settled():
                break
        except OSError:
            break
    return time.monotonic() - started


def record_seconds(name: str, seconds: float) -> None:
    """Replaces a record in one rename, so a reader never sees half of one. A record that cannot
    be written costs only the next push's choice of whether to wait."""
    from hoglint.ledger.cache import write_atomic  # noqa: PLC0415 - kept off the --background path

    try:
        write_atomic(warm_dir() / name, f"{seconds:.3f}\n".encode())
    except OSError:
        return


class WarmLock(FileLock):
    """One warm per commit and engine on this machine, one of the merge base and one of the head,
    and the head scan slots: a `FileLock` on a file under hoglint's cache root. The files stay. A
    merge base's and a slot's are empty; a head's holds the wall time its scan started while a
    warm holds it (`note_start`)."""

    def __init__(self, name: str) -> None:
        super().__init__(warm_dir() / f"{name}.lock")

    @classmethod
    def of_base(cls, base: str, engine: str) -> WarmLock:
        return cls(f"{base}-{engine}")

    @classmethod
    def of_head(cls, head: str, engine: str) -> WarmLock:
        """Named apart from a merge base's lock: a commit can be both, as right after a checkout
        of the upstream."""
        return cls(f"head-{head}-{engine}")

    @classmethod
    def slot(cls, number: int) -> WarmLock:
        return cls(f"head-slot-{number}")

    @classmethod
    def reap_heads(cls) -> None:
        """Unlinks the head locks older than `HEAD_LOCK_AGE` that it can take at once. Each warmed
        commit leaves one, and the cache's prune never walks this directory. A file is unlinked
        only while this process holds its lock, so no warm holds the file that goes; one that
        opened it just before then holds a file no longer named, which only matters for a warm of
        the same old head, and none runs. A lock that cannot be read or taken stays."""
        cutoff = time.time() - HEAD_LOCK_AGE
        for path in sorted(warm_dir().glob("head-*.lock")):
            name = path.name.removesuffix(".lock")
            if name.startswith("head-slot-"):
                continue
            try:
                if path.lstat().st_mtime > cutoff:
                    continue
                lock = cls(name)
                if not lock.take():
                    continue
            except OSError:
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            finally:
                lock.release()

    def held_elsewhere(self) -> bool:
        """Whether a warm holds the lock now. It takes the lock and lets go at once."""
        if self.take():
            self.release()
            return False
        return True

    def note_start(self, at: float | None) -> None:
        """Writes `at`, the wall time a head scan started, into the held lock's file, or empties
        the file while the scan has not started. A note that fails costs only a pre-push's
        estimate, which then reads a scan that has not started."""
        if self.fd is None:
            return
        with contextlib.suppress(OSError):
            os.ftruncate(self.fd, 0)
            if at is not None:
                os.pwrite(self.fd, f"{at!r}\n".encode(), 0)

    def scan_seconds(self) -> float:
        """How long the scan of the warm that holds this lock has run, by the wall clock; 0 when it
        has not started or the file does not read as a time."""
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            return 0.0
        try:
            raw = os.read(fd, 64)
        except OSError:
            return 0.0
        finally:
            os.close(fd)
        started = finite(raw.decode(errors="replace").strip())
        if started is None:
            return 0.0
        return max(0.0, time.time() - started)


# ── the child compare ─────────────────────────────────────────────


@dataclass
class ChildRun:
    """How a child ended: its exit status (negative: the signal that ended it), whether the
    deadline stopped it, and the last line of its stderr when it was captured."""

    status: int
    timed_out: bool = False
    last_line: str = ""


def hoglint_command(repo: Path, *args: str) -> list[str]:
    """This interpreter and this hoglint. `-P` keeps the working directory off the import path,
    so a `hoglint` directory in the repo never shadows the engine."""
    return [sys.executable, "-P", "-m", "hoglint", "--repo", str(repo), *args]


def signal_group(child: subprocess.Popen[bytes], signum: int) -> bool:
    """Sends `signum` to the child's process group: the child and every process it started that
    did not leave the group, such as a pinned base engine or its installer. False when no process
    of the group is left. Signal 0 only asks."""
    try:
        os.killpg(child.pid, signum)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def end(child: subprocess.Popen[bytes]) -> None:
    """Stops the child's process group: TERM, then KILL to what is left of it `KILL_AFTER`
    seconds later. The child unwinds through its own handler meanwhile and removes its checkouts.
    Called also when the child exited on its own, so nothing it started outlives it. Without
    POSIX process groups, only the child is stopped."""
    if not posix():
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(KILL_AFTER)
            except subprocess.TimeoutExpired:
                child.kill()
        child.wait()
        return
    if not signal_group(child, signal.SIGTERM):
        child.wait()
        return
    until = time.monotonic() + KILL_AFTER
    with contextlib.suppress(subprocess.TimeoutExpired):
        child.wait(KILL_AFTER)
    while time.monotonic() < until and signal_group(child, 0):
        time.sleep(POLL_SECONDS)
    signal_group(child, signal.SIGKILL)
    child.wait()


def run_child(command: list[str], repo: Path, deadline: float, quiet: bool) -> ChildRun:
    """Runs `command` in `repo` with stdin closed and git's repository variables removed, in a
    process group of its own, and stops that group at `deadline` seconds. `quiet` sends its
    stdout away and keeps the last line of its stderr; else both pass through. The child gets no
    Ctrl-C from the terminal: Ctrl-C or a TERM to this process stops its group first."""
    with tempfile.TemporaryFile() as errors:
        child = subprocess.Popen(
            command,
            cwd=repo,
            env=git_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL if quiet else None,
            stderr=errors if quiet else None,
            start_new_session=posix(),
        )
        timed_out = False
        try:
            child.wait(deadline)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            end(child)
        errors.seek(0)
        lines = errors.read().decode(errors="replace").strip().splitlines()
    return ChildRun(child.returncode, timed_out, lines[-1] if lines else "")


def read_json(path: Path) -> dict[str, Any] | None:
    """The object a child wrote to `path`; None when it wrote none that reads."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# ── outcomes ──────────────────────────────────────────────────────


def write_outcome(path: Path | None, outcome: dict[str, Any]) -> None:
    """Writes one outcome object. A file that cannot be written costs one line, never the exit."""
    if path is None:
        return
    try:
        path.write_text(json.dumps(outcome, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    except OSError as error:
        sys.stderr.write(f"hoglint: could not write {path}: {error}\n")


@dataclass
class WarmOutcome:
    """What `hook warm` did, for the merge base (`outcome`, `reason`) and for the head
    (`head_outcome`, `head_reason`); `hoglint help json` describes the object. The head's outcome
    is empty while the head has none, and stays empty when there is no head to warm."""

    started: float
    merge_base: str = ""
    engine: str = ""
    outcome: str = ""
    reason: str = ""
    warm_exit: int | None = None
    base_engine: str = ""
    base_seconds: float | None = None
    head: str = ""
    head_outcome: str = ""
    head_reason: str = ""
    head_seconds: float | None = None

    def exit_code(self) -> int:
        """3 when either part timed out or could not run, else 0."""
        head_exit = WARM_EXITS[self.head_outcome] if self.head_outcome else PASS
        return max(WARM_EXITS[self.outcome], head_exit)

    def fail(self, reason: str) -> None:
        """Each part with no outcome yet could not run: a stop, a crash, an engine with no id."""
        if not self.outcome:
            self.outcome, self.reason = WARM_COULD_NOT_RUN, reason
        if self.head and not self.head_outcome:
            self.head_outcome, self.head_reason = WARM_COULD_NOT_RUN, reason

    def to_json(self) -> dict[str, Any]:
        return {
            "format": HOOK_FORMAT,
            "command": "hook warm",
            "merge_base": self.merge_base or None,
            "engine": self.engine or None,
            "base_engine": self.base_engine or None,
            "outcome": self.outcome,
            "reason": self.reason,
            "exit_code": self.exit_code(),
            "warm_exit": self.warm_exit,
            "base_seconds": round(self.base_seconds, 3) if self.base_seconds is not None else None,
            "head": self.head or None,
            "head_outcome": self.head_outcome or None,
            "head_reason": self.head_reason,
            "head_seconds": round(self.head_seconds, 3) if self.head_seconds is not None else None,
            "duration_seconds": round(time.monotonic() - self.started, 3),
        }


@dataclass
class PrePushOutcome:
    """What `hook pre-push` did; `hoglint help json` describes the object."""

    started: float
    head: str
    upstream: str
    merge_base: str = ""
    outcome: str = PUSH_COULD_NOT_RUN
    reason: str = ""
    exit_code: int = COULD_NOT_RUN
    waited: float = 0.0
    head_waited: float = 0.0
    compare: dict[str, Any] | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "format": HOOK_FORMAT,
            "command": "hook pre-push",
            "head": self.head,
            "upstream": self.upstream,
            "merge_base": self.merge_base or None,
            "outcome": self.outcome,
            "reason": self.reason,
            "exit_code": self.exit_code,
            "waited_seconds": round(self.waited, 3),
            "head_waited_seconds": round(self.head_waited, 3),
            "total_seconds": round(time.monotonic() - self.started, 3),
            "compare": self.compare,
        }


# ── hook warm ─────────────────────────────────────────────────────


class Warm:
    """`hoglint hook warm`: one warm of the merge base of HEAD and `upstream`."""

    def __init__(self, repo: Path, upstream: str, deadline: float, json_out: Path | None) -> None:
        self.repo = repo
        self.upstream = upstream
        self.deadline = deadline
        self.json_out = json_out

    def background(self) -> int:
        """Starts this warm in the foreground in a new session, with no terminal and no pipe of
        git's, and returns at once. It runs no git and imports no engine: git waits for its hooks."""
        command = hoglint_command(self.repo, "hook", "warm", "--upstream", self.upstream)
        command += ["--deadline", str(self.deadline)]
        if self.json_out is not None:
            command += ["--json-out", str(self.json_out.resolve())]
        try:
            subprocess.Popen(
                command,
                cwd=self.repo,
                env=git_env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as error:
            sys.stderr.write(f"hoglint hook warm: could not start the background warm: {error}\n")
            return COULD_NOT_RUN
        return PASS

    def run(self) -> int:
        outcome = WarmOutcome(time.monotonic())
        try:
            self.decide(outcome)
        except (KeyboardInterrupt, Stopped) as error:
            outcome.fail("interrupted" if isinstance(error, KeyboardInterrupt) else "stopped by SIGTERM")
        except Exception as error:  # noqa: BLE001 - a warm that cannot run exits 3 with its outcome
            outcome.fail(failure(error))
        write_outcome(self.json_out, outcome.to_json())
        if WARM_EXITS[outcome.outcome] != PASS:
            sys.stderr.write(f"hoglint hook warm: {outcome.outcome}: {outcome.reason}\n")
        if outcome.head_outcome and WARM_EXITS[outcome.head_outcome] != PASS:
            sys.stderr.write(f"hoglint hook warm: head {outcome.head_outcome}: {outcome.head_reason}\n")
        return outcome.exit_code()

    def decide(self, outcome: WarmOutcome) -> None:
        """The merge base first, then HEAD: the push reads both. The head's summary does not
        depend on the merge base, so the head is warmed whatever became of the merge base."""
        not_root = repo_problem(self.repo)
        if not_root:
            outcome.outcome, outcome.reason = WARM_COULD_NOT_RUN, not_root
            return
        outcome.head = commit_of(self.repo, "HEAD")
        outcome.merge_base, why = merge_base(self.repo, self.upstream, outcome.head or "HEAD")
        if not outcome.merge_base:
            outcome.outcome, outcome.reason = NO_MERGE_BASE, why
            if not outcome.head:
                return
        from hoglint.cli import engine_id  # noqa: PLC0415 - kept off the --background path

        try:
            outcome.engine = engine_id()
        except Exception as error:  # noqa: BLE001 - an engine that cannot name itself cannot warm
            outcome.fail(f"the engine has no id: {error}")
            return
        # The lowest CPU priority, which both children inherit.
        os.nice(19)
        WarmLock.reap_heads()
        if outcome.merge_base:
            started = time.monotonic()
            try:
                self.warm_merge_base(outcome)
            finally:
                outcome.base_seconds = time.monotonic() - started
        if outcome.head:
            started = time.monotonic()
            try:
                self.warm_head(outcome, started + self.deadline)
            finally:
                outcome.head_seconds = time.monotonic() - started

    def warm_merge_base(self, outcome: WarmOutcome) -> None:
        lock = WarmLock.of_base(outcome.merge_base, outcome.engine)
        try:
            taken = lock.take()
        except OSError as error:
            outcome.outcome, outcome.reason = WARM_COULD_NOT_RUN, f"the warm lock {lock.path} does not open: {error}"
            return
        if not taken:
            outcome.outcome, outcome.reason = RUNNING_ELSEWHERE, f"another warm holds {lock.path}"
            return
        try:
            child = self.warm_base(outcome)
        finally:
            lock.release()
        if child.timed_out:
            outcome.outcome, outcome.reason = TIMEOUT, f"the warm took longer than {self.deadline:g} seconds"
        elif outcome.outcome not in (STORED, WARMED):
            said = f": {child.last_line}" if child.last_line else ""
            outcome.outcome = WARM_COULD_NOT_RUN
            outcome.reason = f"`hoglint warm-base` exited {child.status} and stored no summary of the merge base{said}"

    def warm_base(self, outcome: WarmOutcome) -> ChildRun:
        """`hoglint warm-base` of the merge base: the lookup in the store, and on a miss the scan
        of the merge base under the engine it pins. Both run in the child, so the deadline holds
        the lookup too, which may install the pinned engine."""
        with tempfile.TemporaryDirectory(prefix="hoglint-warm-") as work:
            out = Path(work) / "warm.json"
            command = hoglint_command(self.repo, "warm-base", "--base", outcome.merge_base, "--out", str(out))
            child = run_child(command, self.repo, self.deadline, quiet=True)
            outcome.warm_exit = child.status
            said = read_json(out) if child.status == 0 else None
        if said is not None:
            outcome.outcome = str(said.get("outcome", ""))
            outcome.base_engine = str(said.get("base_engine", ""))
        return child

    def superseded(self, outcome: WarmOutcome) -> bool:
        """Whether HEAD moved off the head this warm started with. The warm the newer commit
        started stores that one, so this warm's scan would be wasted."""
        now = commit_of(self.repo, "HEAD")
        if now == outcome.head:
            return False
        outcome.head_outcome = SUPERSEDED
        outcome.head_reason = f"HEAD names {short(now) or 'no commit'} now, not {short(outcome.head)}"
        return True

    def warm_head(self, outcome: WarmOutcome, until: float) -> None:
        """The head's summary, under the lock of the head and engine, by `until`. HEAD is checked
        before the lock is taken, and again once a scan slot is held (`scan_head`)."""
        if self.superseded(outcome):
            return
        lock = WarmLock.of_head(outcome.head, outcome.engine)
        try:
            taken = lock.take()
        except OSError as error:
            outcome.head_outcome = WARM_COULD_NOT_RUN
            outcome.head_reason = f"the warm lock {lock.path} does not open: {error}"
            return
        if not taken:
            outcome.head_outcome, outcome.head_reason = RUNNING_ELSEWHERE, f"another warm holds {lock.path}"
            return
        try:
            lock.note_start(None)
            self.scan_head(outcome, lock, until)
        finally:
            lock.release()

    def scan_head(self, outcome: WarmOutcome, lock: WarmLock, until: float) -> None:
        """`hoglint warm-head` in one of the machine's head scan slots, waited for until `until`.
        The lookup runs first and takes no slot, so a head the store holds (after a full pre-commit
        check) never waits behind other warms' scans. The held head lock gets the time the scan
        starts, which a pre-push reads."""
        child, _ = self.run_warm_head(outcome, until - time.monotonic(), lookup_only=True)
        if outcome.head_outcome == STORED:
            return
        if child.timed_out or outcome.head_outcome != MISSING:
            self.head_failed(outcome, child)
            return
        outcome.head_outcome = ""
        slot = self.free_slot(until)
        if slot is None:
            outcome.head_outcome = TIMEOUT
            outcome.head_reason = f"no head scan slot came free within {self.deadline:g} seconds"
            return
        try:
            if self.superseded(outcome):
                return
            lock.note_start(time.time())
            child, took = self.run_warm_head(outcome, until - time.monotonic())
        finally:
            slot.release()
        if child.timed_out or outcome.head_outcome not in (STORED, WARMED):
            self.head_failed(outcome, child)
        elif outcome.head_outcome == WARMED:
            record_seconds(WARM_HEAD_SCAN, took)

    def head_failed(self, outcome: WarmOutcome, child: ChildRun) -> None:
        if child.timed_out:
            outcome.head_outcome = TIMEOUT
            outcome.head_reason = f"the head's warm took longer than {self.deadline:g} seconds"
            return
        said = f": {child.last_line}" if child.last_line else ""
        outcome.head_outcome = WARM_COULD_NOT_RUN
        outcome.head_reason = f"`hoglint warm-head` exited {child.status} and stored no summary of the head{said}"

    @staticmethod
    def free_slot(until: float) -> WarmLock | None:
        """One of the `HEAD_SLOTS` head scan slots, taken; None when none came free by `until`."""
        slots = [WarmLock.slot(number) for number in range(HEAD_SLOTS)]
        while True:
            for slot in slots:
                if slot.take():
                    return slot
            if time.monotonic() >= until:
                return None
            time.sleep(POLL_SECONDS)

    def run_warm_head(self, outcome: WarmOutcome, deadline: float, lookup_only: bool = False) -> tuple[ChildRun, float]:
        """`hoglint warm-head` of the head, and its wall time: the lookup in the store, and on a
        miss the run of the head as compare runs it, or with `lookup_only` the outcome `missing`.
        The time is what a pre-push's estimate reads a warm's scan against (`WARM_HEAD_SCAN`)."""
        with tempfile.TemporaryDirectory(prefix="hoglint-warm-") as work:
            out = Path(work) / "warm.json"
            command = hoglint_command(self.repo, "warm-head", "--head", outcome.head, "--out", str(out))
            if lookup_only:
                command = [*command, "--lookup-only"]
            started = time.monotonic()
            child = run_child(command, self.repo, deadline, quiet=True)
            took = time.monotonic() - started
            said = read_json(out) if child.status == 0 else None
        if said is not None:
            outcome.head_outcome = str(said.get("outcome", ""))
        return child, took


# ── hook pre-push ─────────────────────────────────────────────────


class PrePush:
    """`hoglint hook pre-push`: compare one pushed commit with its merge base with `upstream`."""

    def __init__(
        self, repo: Path, head: str, upstream: str, deadline: float, wait: float, json_out: Path | None
    ) -> None:
        self.repo = repo
        self.head = head
        self.upstream = upstream
        self.deadline = deadline
        self.wait = wait
        self.json_out = json_out

    def run(self) -> int:
        outcome = PrePushOutcome(time.monotonic(), self.head, self.upstream)
        try:
            self.decide(outcome)
        except KeyboardInterrupt:
            outcome.exit_code, outcome.reason = INTERRUPTED, "interrupted"
        except Stopped:
            outcome.exit_code, outcome.reason = COULD_NOT_RUN, "stopped by SIGTERM"
        except Exception as error:  # noqa: BLE001 - exit 1 would block the push: this is hoglint that could not run
            outcome.outcome, outcome.exit_code, outcome.reason = PUSH_COULD_NOT_RUN, COULD_NOT_RUN, failure(error)
        write_outcome(self.json_out, outcome.to_json())
        self.say(outcome)
        return outcome.exit_code

    def say(self, outcome: PrePushOutcome) -> None:
        """One line, unless compare passed; compare's own output names each problem."""
        commit = short(self.head)
        if outcome.outcome == PUSH_BLOCK:
            sys.stderr.write(
                f"hoglint hook pre-push: {commit} does not pass (compare exit {outcome.exit_code}). "
                "Fix what hoglint lists above, commit, and push again.\n"
            )
        elif outcome.outcome == PUSH_COULD_NOT_RUN:
            reason = outcome.reason.rstrip(".")
            sys.stderr.write(f"hoglint hook pre-push: hoglint did not judge {commit}, because {reason}.\n")

    def decide(self, outcome: PrePushOutcome) -> None:
        not_root = repo_problem(self.repo)
        if not_root:
            outcome.reason = not_root
            return
        outcome.merge_base, why = merge_base(self.repo, self.upstream, self.head)
        if not outcome.merge_base:
            outcome.reason = f"{why}. {FETCH_FIX}"
            return
        engine = self.engine() if posix() and self.wait > 0 else ""
        outcome.waited = self.wait_for_warm(outcome.merge_base, engine)
        outcome.head_waited = self.wait_for_head(engine, self.wait - outcome.waited)
        with tempfile.TemporaryDirectory(prefix="hoglint-pre-push-") as work:
            out = Path(work) / "compare.json"
            command = hoglint_command(self.repo, "compare", "--base", outcome.merge_base, "--head", self.head)
            started = time.monotonic()
            child = run_child([*command, "--json-out", str(out)], self.repo, self.deadline, quiet=False)
            took = time.monotonic() - started
            outcome.compare = read_json(out)
        if not child.timed_out and child.status in (0, 1, 2):
            self.record_own_scan(outcome.compare, took)
        if child.timed_out:
            outcome.reason = f"compare took longer than {self.deadline:g} seconds"
        elif child.status == 0:
            outcome.outcome, outcome.exit_code = PUSH_PASS, 0
        elif child.status in (1, 2):
            outcome.outcome, outcome.exit_code = PUSH_BLOCK, child.status
            outcome.reason = "compare found new problems" if child.status == 1 else "compare could not decide"
        elif child.status == COULD_NOT_RUN:
            outcome.reason = "compare could not run (exit 3)"
        else:
            outcome.reason = f"compare ended with status {child.status}"

    @staticmethod
    def engine() -> str:
        """This engine's id, which names the warm locks; empty when it has none, so no wait is
        ever a failed push."""
        try:
            from hoglint.cli import engine_id  # noqa: PLC0415 - the engine is imported only when needed

            return engine_id()
        except Exception:  # noqa: BLE001 - no wait is ever a failed push
            return ""

    def wait_for_warm(self, base: str, engine: str) -> float:
        """Waits while a warm of `base` under `engine` holds its lock, at most `wait` seconds by
        the clock, and returns the seconds waited. A lock that cannot be read is no warm."""
        if not engine:
            return 0.0
        try:
            lock = WarmLock.of_base(base, engine)
            if not lock.held_elsewhere():
                return 0.0
        except Exception:  # noqa: BLE001 - no wait is ever a failed push
            return 0.0
        sys.stderr.write(
            f"hoglint hook pre-push: waiting up to {self.wait:g} seconds for the warm of merge base {short(base)}\n"
        )
        return poll(lambda: not lock.held_elsewhere(), self.wait)

    def wait_for_head(self, engine: str, budget: float) -> float:
        """Waits while a warm of the pushed commit under `engine` holds its lock and the rest of
        its scan is shorter than a scan of this push's own, at most `budget` seconds, and returns
        the seconds waited. The rest is this machine's last recorded warm head scan less the time
        the warm's scan has run (0 while it waits for a slot); a scan of the push's own is the
        last recorded push that ran the head. Without both records the push scans at once. A held
        lock stands for a head the store lacks: a warm that finds it stored lets go within its
        lookup."""
        if not engine or budget <= 0:
            return 0.0
        try:
            warm_scan = recorded_seconds(WARM_HEAD_SCAN)
            own_scan = recorded_seconds(PUSH_HEAD_SCAN)
            if warm_scan is None or own_scan is None:
                return 0.0
            head = commit_of(self.repo, self.head)
            if not head:
                return 0.0
            lock = WarmLock.of_head(head, engine)

            def settled() -> bool:
                return not lock.held_elsewhere() or warm_scan - lock.scan_seconds() >= own_scan

            if settled():
                return 0.0
        except Exception:  # noqa: BLE001 - no wait is ever a failed push
            return 0.0
        sys.stderr.write(
            f"hoglint hook pre-push: waiting up to {budget:g} seconds for the warm of {short(head)}, "
            "which should end before a scan of this push's own\n"
        )
        return poll(settled, budget)

    @staticmethod
    def record_own_scan(compare: dict[str, Any] | None, took: float) -> None:
        """Records how long compare took when it ran the head and read the base from the store: a
        scan of the push's own, which the next push weighs against a warm's rest. A compare that
        scanned the base too would record far more than a head scan."""
        if compare is None:
            return
        head, base = compare.get("head"), compare.get("base")
        if not isinstance(head, dict) or not isinstance(base, dict):
            return
        if head.get("from_store") is False and base.get("from_store") is True:
            record_seconds(PUSH_HEAD_SCAN, took)


# ── the command line ──────────────────────────────────────────────


def seconds(value: str) -> float:
    number = finite(value)
    if number is None or number <= 0:
        raise argparse.ArgumentTypeError(f"{value}: a finite number of seconds above 0")
    return number


def wait_seconds(value: str) -> float:
    number = finite(value)
    if number is None or number < 0:
        raise argparse.ArgumentTypeError(f"{value}: a finite number of seconds, 0 or more")
    return number


def add_hook_parser(sub: Any) -> None:
    """`hoglint hook warm` and `hoglint hook pre-push`, under the main parser's subcommands."""
    hook = sub.add_parser("hook", help="the commands a repository's git hooks run; `hoglint help hook` describes them")
    hooks = hook.add_subparsers(dest="hook", required=True)
    warm = hooks.add_parser(
        "warm",
        help="store the summaries of the merge base of HEAD and --upstream and of HEAD, so a later compare reads both",
    )
    warm.add_argument("--upstream", required=True, metavar="REV", help="the upstream branch, such as origin/main")
    warm.add_argument(
        "--background", action="store_true", help="start the warm in its own session and return at once, with no output"
    )
    warm.add_argument(
        "--deadline",
        type=seconds,
        default=WARM_DEADLINE,
        metavar="SECONDS",
        help=f"stop the merge base's warm, and the head's, after this many seconds each: TERM, then KILL "
        f"{KILL_AFTER} s later (default {WARM_DEADLINE})",
    )
    warm.add_argument("--json-out", type=Path, metavar="PATH", help="write one outcome object to this file")
    push = hooks.add_parser("pre-push", help="compare one pushed commit with its merge base with --upstream")
    push.add_argument("--head", required=True, metavar="SHA", help="the pushed commit")
    push.add_argument("--upstream", required=True, metavar="REV", help="the upstream branch, such as origin/main")
    push.add_argument(
        "--deadline",
        type=seconds,
        default=PRE_PUSH_DEADLINE,
        metavar="SECONDS",
        help=f"stop the compare after this many seconds: TERM, then KILL {KILL_AFTER} s later (default "
        f"{PRE_PUSH_DEADLINE}); exit 3",
    )
    push.add_argument(
        "--wait",
        type=wait_seconds,
        default=PRE_PUSH_WAIT,
        metavar="SECONDS",
        help=f"wait at most this long in all (default {PRE_PUSH_WAIT}) for a warm of the same merge base to end, "
        "and for a warm of the pushed commit that should end before a scan of the push's own; it does not "
        "shorten the deadline",
    )
    push.add_argument("--json-out", type=Path, metavar="PATH", help="write one outcome object to this file")


def run_hook(args: argparse.Namespace) -> int:
    """Runs a hook command with SIGTERM raised as `Stopped`, so its compare is stopped first."""
    repo = args.repo.resolve()
    if args.hook == "warm" and not posix():
        sys.stderr.write("hoglint hook warm is not supported on this system; it needs POSIX file locks.\n")
        return COULD_NOT_RUN
    if args.hook == "warm" and args.background:
        return Warm(repo, args.upstream, args.deadline, args.json_out).background()
    previous = signal.signal(signal.SIGTERM, stop)
    try:
        if args.hook == "warm":
            return Warm(repo, args.upstream, args.deadline, args.json_out).run()
        return PrePush(repo, args.head, args.upstream, args.deadline, args.wait, args.json_out).run()
    finally:
        signal.signal(signal.SIGTERM, previous)


def is_hook(argv: list[str]) -> bool:
    """Whether the command line runs `hoglint hook`: its first word that is no global option."""
    position = 0
    while position < len(argv):
        word = argv[position]
        if word in ("--repo", "--engine"):
            position += 2
            continue
        if word.startswith(("--repo=", "--engine=")):
            position += 1
            continue
        return word == "hook"
    return False


def hook_parser() -> argparse.ArgumentParser:
    """The main parser's global options and `hook`, without the rest of the command line, whose
    module imports the engine."""
    main = argparse.ArgumentParser(prog="hoglint")
    main.add_argument("--repo", type=Path, default=Path.cwd())
    main.add_argument("--engine", default="native")
    sub = main.add_subparsers(dest="command", required=True)
    add_hook_parser(sub)
    return main


def main(argv: list[str]) -> int:
    return run_hook(hook_parser().parse_args(argv))
