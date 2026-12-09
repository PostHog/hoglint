"""`hoglint hook warm` and `hoglint hook pre-push`: the engine's side of a repository's git hooks.

`hook warm` stores the summary of the merge base of HEAD and an upstream, so that a later
`compare --base <merge base> --head <commit>` reads it from the store and does not scan the base.
`hook pre-push` runs that compare for one pushed commit, with a deadline, after it waits for a
warm of the same merge base to end. Each writes one outcome object with `--json-out`.

A repository's hooks keep what is theirs: which engine runs for which commit, when to warm, which
upstream, and what to do with the outcome. `hoglint help hook` describes both commands.

This module imports no engine code at its top: `hoglint hook warm --background` must return to
git, which waits for its hooks, before Python has loaded the engine. The engine is imported only
when a command needs it (`base_warmed`, `engine_id`).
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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hoglint.ledger.errors import RepoRootError
from hoglint.ledger.listing import check_root, git_env

# The version of the outcome objects `--json-out` writes; `hoglint help json` describes them.
HOOK_FORMAT = 1
WARM_DEADLINE = 300
PRE_PUSH_DEADLINE = 120
PRE_PUSH_WAIT = 60
# Seconds from the TERM at the deadline to the KILL, so a run that hangs while it shuts down
# cannot hold its caller.
KILL_AFTER = 5
# How often a waiting pre-push tries the warm's lock.
POLL_SECONDS = 0.2
PASS = 0
COULD_NOT_RUN = 3
INTERRUPTED = 130

# Outcomes of `hook warm`.
STORED = "stored"
WARMED = "warmed"
RUNNING_ELSEWHERE = "running-elsewhere"
NO_MERGE_BASE = "no-merge-base"
TIMEOUT = "timeout"
WARM_COULD_NOT_RUN = "could-not-run"
WARM_EXITS = {STORED: 0, WARMED: 0, RUNNING_ELSEWHERE: 0, NO_MERGE_BASE: 0, TIMEOUT: 3, WARM_COULD_NOT_RUN: 3}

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


# ── the warm lock ─────────────────────────────────────────────────


class WarmLock:
    """One warm per merge base and engine on this machine: an exclusive `flock` on a file under
    hoglint's cache root. The kernel releases it when its holder ends, however it ends, so there
    are no pid files and no stale-lock rules. The file opens with O_NOFOLLOW, so a link another
    process put at its path is an error, never a file elsewhere. The files stay: each is empty."""

    def __init__(self, base: str, engine: str) -> None:
        from hoglint.ledger.cache import WARM_LOCKS, cache_root  # noqa: PLC0415 - kept off the --background path

        self.path = cache_root() / WARM_LOCKS / f"{base}-{engine}.lock"
        self.fd: int | None = None

    def open(self) -> int:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)

    def take(self) -> bool:
        """Takes the lock and holds it until `release` or the end of the process; False when
        another process holds it. OSError when the file cannot be opened."""
        import fcntl  # noqa: PLC0415 - POSIX only

        fd = self.open()
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        self.fd = fd
        return True

    def release(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def held_elsewhere(self) -> bool:
        """Whether a warm holds the lock now. It takes the lock and lets go at once."""
        if self.take():
            self.release()
            return False
        return True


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


def read_compare(path: Path) -> dict[str, Any] | None:
    """The object compare wrote with `--json-out`; None when it wrote none that reads."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def from_store(compare: dict[str, Any] | None, side: str) -> bool | None:
    if compare is None or not isinstance(compare.get(side), dict):
        return None
    return compare[side].get("from_store")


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
    """What `hook warm` did; `hoglint help json` describes the object."""

    started: float
    merge_base: str = ""
    engine: str = ""
    outcome: str = ""
    reason: str = ""
    compare_exit: int | None = None
    compare: dict[str, Any] | None = None

    def exit_code(self) -> int:
        return WARM_EXITS[self.outcome]

    def to_json(self) -> dict[str, Any]:
        return {
            "format": HOOK_FORMAT,
            "command": "hook warm",
            "merge_base": self.merge_base or None,
            "engine": self.engine or None,
            "outcome": self.outcome,
            "reason": self.reason,
            "exit_code": self.exit_code(),
            "compare_exit": self.compare_exit,
            "duration_seconds": round(time.monotonic() - self.started, 3),
            "base_from_store": from_store(self.compare, "base"),
            "head_from_store": from_store(self.compare, "head"),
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
            stopped = "interrupted" if isinstance(error, KeyboardInterrupt) else "stopped by SIGTERM"
            outcome.outcome, outcome.reason = WARM_COULD_NOT_RUN, stopped
        except Exception as error:  # noqa: BLE001 - a warm that cannot run exits 3 with its outcome
            outcome.outcome, outcome.reason = WARM_COULD_NOT_RUN, failure(error)
        write_outcome(self.json_out, outcome.to_json())
        if outcome.exit_code() != PASS:
            sys.stderr.write(f"hoglint hook warm: {outcome.outcome}: {outcome.reason}\n")
        return outcome.exit_code()

    def decide(self, outcome: WarmOutcome) -> None:
        not_root = repo_problem(self.repo)
        if not_root:
            outcome.outcome, outcome.reason = WARM_COULD_NOT_RUN, not_root
            return
        outcome.merge_base, why = merge_base(self.repo, self.upstream, "HEAD")
        if not outcome.merge_base:
            outcome.outcome, outcome.reason = NO_MERGE_BASE, why
            return
        from hoglint.cli import engine_id  # noqa: PLC0415 - kept off the --background path

        try:
            outcome.engine = engine_id()
        except Exception as error:  # noqa: BLE001 - an engine that cannot name itself cannot warm
            outcome.outcome, outcome.reason = WARM_COULD_NOT_RUN, f"the engine has no id: {error}"
            return
        lock = WarmLock(outcome.merge_base, outcome.engine)
        try:
            taken = lock.take()
        except OSError as error:
            outcome.outcome, outcome.reason = WARM_COULD_NOT_RUN, f"the warm lock {lock.path} does not open: {error}"
            return
        if not taken:
            outcome.outcome, outcome.reason = RUNNING_ELSEWHERE, f"another warm holds {lock.path}"
            return
        try:
            if self.stored(outcome.merge_base):
                outcome.outcome = STORED
                return
            child = self.compare(outcome)
            if child.timed_out:
                outcome.outcome, outcome.reason = TIMEOUT, f"compare took longer than {self.deadline:g} seconds"
            elif self.stored(outcome.merge_base):
                outcome.outcome = WARMED
            else:
                said = f": {child.last_line}" if child.last_line else ""
                outcome.outcome = WARM_COULD_NOT_RUN
                outcome.reason = f"compare exited {child.status} and stored no summary of the merge base{said}"
        finally:
            lock.release()

    def stored(self, base: str) -> bool:
        """Whether the merge base's summary is stored. A lookup that fails is a miss: it may cost
        a scan, never a failed warm."""
        from hoglint.cli import base_warmed  # noqa: PLC0415 - kept off the --background path

        try:
            return bool(base_warmed(self.repo, base))
        except Exception:  # noqa: BLE001 - a cache problem is never a failed run
            return False

    def compare(self, outcome: WarmOutcome) -> ChildRun:
        """The compare of the merge base against itself, at the lowest CPU priority."""
        os.nice(19)
        with tempfile.TemporaryDirectory(prefix="hoglint-warm-") as work:
            out = Path(work) / "compare.json"
            command = hoglint_command(self.repo, "compare", "--base", outcome.merge_base, "--head", outcome.merge_base)
            child = run_child([*command, "--json-out", str(out)], self.repo, self.deadline, quiet=True)
            outcome.compare_exit = child.status
            outcome.compare = read_compare(out)
        return child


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
        outcome.waited = self.wait_for_warm(outcome.merge_base)
        with tempfile.TemporaryDirectory(prefix="hoglint-pre-push-") as work:
            out = Path(work) / "compare.json"
            command = hoglint_command(self.repo, "compare", "--base", outcome.merge_base, "--head", self.head)
            child = run_child([*command, "--json-out", str(out)], self.repo, self.deadline, quiet=False)
            outcome.compare = read_compare(out)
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

    def wait_for_warm(self, base: str) -> float:
        """Waits while a warm of `base` under this engine holds its lock, at most `wait` seconds
        by the clock, and returns the seconds waited. A lock that cannot be read is no warm."""
        if not posix() or self.wait <= 0:
            return 0.0
        try:
            from hoglint.cli import engine_id  # noqa: PLC0415 - the engine is imported only when needed

            lock = WarmLock(base, engine_id())
            if not lock.held_elsewhere():
                return 0.0
        except Exception:  # noqa: BLE001 - no wait is ever a failed push
            return 0.0
        sys.stderr.write(
            f"hoglint hook pre-push: waiting up to {self.wait:g} seconds for the warm of merge base {short(base)}\n"
        )
        started = time.monotonic()
        until = started + self.wait
        while time.monotonic() < until:
            time.sleep(POLL_SECONDS)
            try:
                if not lock.held_elsewhere():
                    break
            except OSError:
                break
        return time.monotonic() - started


# ── the command line ──────────────────────────────────────────────


def finite(value: str) -> float | None:
    """The number `value` names; None when it names none, or no finite one (`inf`, `1e309`,
    `nan`), which no deadline or wait can be."""
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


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
        help="store the summary of the merge base of HEAD and --upstream, so a later compare against it reads it",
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
        help=f"stop the compare after this many seconds: TERM, then KILL {KILL_AFTER} s later (default {WARM_DEADLINE})",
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
        help=f"wait at most this long for a warm of the same merge base to end (default {PRE_PUSH_WAIT}); "
        "it does not shorten the deadline",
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
