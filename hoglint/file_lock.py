"""An exclusive `flock` on one file, shared by the warm locks (hoglint/hook.py) and the quick
check's build lock (hoglint/focused/index.py)."""

from __future__ import annotations

import os
from pathlib import Path


class FileLock:
    """An exclusive `flock` on the file at `path`. The kernel releases it when its holder ends,
    however it ends, so there are no pid files and no stale-lock rules. The file opens with
    O_NOFOLLOW, so a link another process put at its path is an error, never a file elsewhere."""

    def __init__(self, path: Path) -> None:
        self.path = path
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
