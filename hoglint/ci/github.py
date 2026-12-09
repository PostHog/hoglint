"""GitHub Actions workflow commands, as the `ci` commands print them.

The runner reads each line of a step's output that starts with `::` as a command. A message can
hold text from outside Hoglint (a path in the pull request, a table name in an archive's
database), so it is escaped the way GitHub's toolkit escapes data: a line break in it cannot end
the command and start another one.
"""

from __future__ import annotations


def escape_data(value: str) -> str:
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def escape_property(value: str) -> str:
    return escape_data(value).replace(":", "%3A").replace(",", "%2C")


def workflow_command(name: str, message: str, properties: dict[str, str] | None = None) -> str:
    """One command line: `::name key=value,...::message`, every part escaped."""
    listed = ",".join(f"{key}={escape_property(value)}" for key, value in (properties or {}).items())
    head = f"{name} {listed}" if listed else name
    return f"::{head}::{escape_data(message)}"
