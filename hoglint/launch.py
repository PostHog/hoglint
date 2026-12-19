"""The `hoglint` command of the wheel, and `python -m hoglint`.

`hoglint hook ...` runs from `hoglint.hook`, which imports no engine code at its top, so `hook warm
--background` returns to git before Python loads the engine. `hoglint --version` returns before
either import, because a commit hook asks for it on every commit. Every other command runs from
`hoglint.cli`.
"""

from __future__ import annotations

import sys

from hoglint import version


def entry() -> int:
    argv = sys.argv[1:]
    if argv == ["--version"]:
        sys.stdout.write(version.text() + "\n")
        return 0

    from hoglint.hook import (  # noqa: PLC0415 - skip hook imports for --version
        is_hook,
        main as hook_main,
    )

    if is_hook(argv):
        return hook_main(argv)
    from hoglint.cli import entry as cli_entry  # noqa: PLC0415 - the engine loads only for its commands

    return cli_entry()
