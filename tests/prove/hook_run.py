"""One `hoglint check --index --lines` as the commit hook runs it, in a process of its own, for the
staged checks of `bin/prove`. It writes what each stored-root reader of the run did, and how many
pack items the process ran, to a JSON file.

Usage: python -m prove.hook_run <stats> <mode> <site> <hoglint arguments...>
  mode  `hook`: the command as the hook runs it.
        `hand-off`: the check is a quick check's hand-off (`FocusedCheck.full_check`), which links
        from a stored root within reach, with the oracle on: a cold link runs beside the partial
        one and the two graphs are compared.
        `far-hand-off`: the same hand-off with every stored root out of reach (`ROOT_REACH` 0), so
        the bound sends it cold, as it does a commit far from the index's tree.
  site  `stub`: the model repository's stub site-packages; `real`: the Python's own.
"""

from __future__ import annotations

import sys
import json
import threading
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from hoglint.cli import Commands, main
from hoglint.core.analysis import AnalysisOptions
from hoglint.core.memo import ItemOutput, ItemRun, PackMemo
from hoglint.core.work import verifying
from hoglint.focused.check import FocusedCheck
from hoglint.native import changes
from hoglint.native.build import NativeBuild
from hoglint.native.changes import Capture
from hoglint.native.source import NativeGraphSource

HOOK = "hook"
HAND_OFF = "hand-off"
FAR_HAND_OFF = "far-hand-off"
HAND_OFF_REASON = "a hand-off bin/prove asks for"
# What a reader's work says about its link: where it linked from, and what the oracle found.
READER_FIELDS = ("full_path", "base", "fallback", "graph_differences", "reused", "rounds", "changed_sources")


def keep_readers(readers: list[Capture]) -> None:
    """Puts every capture `Commands.root_reader` hands out into `readers`, to read its work after
    the run."""
    root_reader = Commands.root_reader

    def kept(self: Commands, tree: str) -> Capture | None:
        reader = root_reader(self, tree)
        if reader is not None:
            readers.append(reader)
        return reader

    Commands.root_reader = kept


def keep_memo_staged(staged: dict[int, bool]) -> None:
    """Notes in `staged`, by capture, whether the pack memo of the capture's build kept the
    subscriptions (`PackMemo.staged`), which only a link from a stored root reads."""
    pack_memo = NativeGraphSource.pack_memo

    def kept(self: NativeGraphSource, options: AnalysisOptions, build: NativeBuild, config_key: str) -> PackMemo | None:
        memo = pack_memo(self, options, build, config_key)
        if options.capture is not None:
            staged[id(options.capture)] = memo is not None and memo.staged
        return memo

    NativeGraphSource.pack_memo = kept


class ItemsRun:
    """How many pack items the process ran (`ItemRun.run`), from any thread: each item the pack
    memo did not serve from a stored frame or subscription."""

    def __init__(self) -> None:
        self.count = 0
        self.lock = threading.Lock()

    def watch(self) -> None:
        run = ItemRun.run
        items = self

        def counted(self: ItemRun, key: str) -> ItemOutput:
            with items.lock:
                items.count += 1
            return run(self, key)

        ItemRun.run = counted


def hand_off(self: FocusedCheck) -> int:
    """`FocusedCheck.run` that goes straight to the quick check's hand-off: the key, the index and
    the quick pass are skipped, and the full check that decides is the hand-off's own."""
    return self.full_check(HAND_OFF_REASON)


class HookRun:
    def __init__(self, stats: Path, mode: str, site: str, args: list[str]) -> None:
        if mode not in (HOOK, HAND_OFF, FAR_HAND_OFF):
            raise SystemExit(f"unknown mode {mode!r}")
        if site not in ("stub", "real"):
            raise SystemExit(f"unknown site {site!r}")
        self.stats = stats
        self.mode = mode
        self.site = site
        self.args = args
        self.readers: list[Capture] = []
        self.memo_staged: dict[int, bool] = {}
        self.items = ItemsRun()

    def reader_work(self) -> list[dict[str, Any]]:
        found = []
        for reader in self.readers:
            work = reader.work or {}
            fields = {name: work.get(name) for name in READER_FIELDS}
            fields["dirty"] = len(work.get("dirty") or [])
            fields["memo_staged"] = self.memo_staged.get(id(reader))
            found.append(fields)
        return found

    def run(self) -> int:
        keep_readers(self.readers)
        keep_memo_staged(self.memo_staged)
        self.items.watch()
        with ExitStack() as stack:
            if self.mode in (HAND_OFF, FAR_HAND_OFF):
                FocusedCheck.run = hand_off
                token = verifying.set(True)
                stack.callback(verifying.reset, token)
            if self.mode == FAR_HAND_OFF:
                changes.ROOT_REACH = 0
            if self.site == "stub":
                from model_repo.harness import stub_site  # noqa: PLC0415 - only the model repository has one

                stack.enter_context(stub_site())
            code = main(self.args)
        self.stats.write_text(json.dumps({"readers": self.reader_work(), "pack_items_run": self.items.count}))
        return code


if __name__ == "__main__":
    stats, mode, site, *rest = sys.argv[1:]
    raise SystemExit(HookRun(Path(stats), mode, site, rest).run())
