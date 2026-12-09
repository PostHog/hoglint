"""The `hoglint` command of the wheel, and `python -m hoglint`.

`hoglint hook ...` runs from `hoglint.hook`, which imports no engine code at its top, so `hook warm
--background` returns to git before Python loads the engine. Every other command runs from
`hoglint.cli`.
"""

from __future__ import annotations

import sys

from hoglint.hook import (
    is_hook,
    main as hook_main,
)


def entry() -> int:
    argv = sys.argv[1:]
    if is_hook(argv):
        return hook_main(argv)
    from hoglint.cli import entry as cli_entry  # noqa: PLC0415 - the engine loads only for its commands

    return cli_entry()
