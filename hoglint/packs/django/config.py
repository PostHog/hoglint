"""Settings of the Django pack, read from a repo's `[django]` table. The pack names no repo."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hoglint.config.schema import as_tuple

SECTION = "django"
ALLOWED_KEYS = frozenset(
    {
        "settings",
        "db_routing",
        "db_alias_template",
        "oracles",
        "settings_proxies",
        "setting_name_helpers",
        "hooks",
        "receiver_decorators",
        "signal_bases",
        "scan_roots",
    }
)
DEFAULT_RECEIVER_DECORATORS = ("django.dispatch.dispatcher.receiver",)
DEFAULT_SIGNAL_BASES = ("django.dispatch.dispatcher.Signal",)


@dataclass(frozen=True)
class SettingsProxy:
    """A third-party settings object whose `X` attribute reads the Django setting `<prefix>X`."""

    name: str
    prefix: str


@dataclass(frozen=True)
class DatabaseRouting:
    """A routing file that maps app labels to databases, and how a database becomes an alias."""

    path: Path
    alias_template: str = "{database}"
    default_alias: str = "default"


@dataclass(frozen=True)
class ModelLabelArgs:
    """The two arguments of a hook call that name a model by Django app label and model name,
    each by keyword name and position."""

    app_label: tuple[str | int, ...]
    model_name: tuple[str | int, ...]


# A `hooks` entry as a table: the hook's name, and the arguments that hand it a callable. A table
# may also name, together, the two arguments that name a model by its label.
HOOK_KEYS = frozenset({"name", "callables"})
LABEL_KEYS = ("app_label", "model_name")


def is_position(item: object) -> bool:
    return isinstance(item, int) and not isinstance(item, bool) and item >= 0


def one_argument(value: object) -> bool:
    """Whether a label key names one argument: its keyword name, its position, or both."""
    if not isinstance(value, list) or not value:
        return False
    names = [item for item in value if isinstance(item, str)]
    positions = [item for item in value if is_position(item)]
    return len(names) + len(positions) == len(value) and len(names) <= 1 and len(positions) <= 1


def label_problems(entry: dict) -> list[str]:
    """What is wrong with a hook table's `app_label` and `model_name`: both or neither, each one
    argument, and the two different arguments."""
    name = entry["name"]
    given = [key for key in LABEL_KEYS if key in entry]
    if not given:
        return []
    if len(given) == 1:
        return [f"hooks entry {name!r}: give both `app_label` and `model_name`, or neither"]
    out = [
        f"hooks entry {name!r}: `{key}` names one argument: a list of its keyword name, its position (0 and up), or both"
        for key in LABEL_KEYS
        if not one_argument(entry[key])
    ]
    if not out and set(entry["app_label"]) & set(entry["model_name"]):
        out.append(f"hooks entry {name!r}: `app_label` and `model_name` must name two different arguments")
    return out


def hook_problems(raw: Any) -> list[str]:
    """What is wrong with a `hooks` list: each entry is a qualified name, or a table with `name`
    and `callables`, the keyword names (strings) and positions (integers) of the arguments that
    hand the hook a callable, and optionally `app_label` and `model_name`, the arguments that name
    a model by its label."""
    out: list[str] = []
    for entry in raw if isinstance(raw, list) else as_tuple(raw):
        if isinstance(entry, str):
            continue
        if (
            not isinstance(entry, dict)
            or not HOOK_KEYS <= set(entry) <= HOOK_KEYS | set(LABEL_KEYS)
            or not isinstance(entry["name"], str)
        ):
            out.append(
                f"hooks entry {entry!r}: a qualified name, or a table of `name` and `callables`,"
                " and optionally both `app_label` and `model_name`"
            )
            continue
        callables = entry["callables"]
        if not isinstance(callables, list) or not all(isinstance(item, str) or is_position(item) for item in callables):
            out.append(f"hooks entry {entry['name']!r}: `callables` lists keyword names and positions (0 and up)")
        out.extend(label_problems(entry))
    return out


def read_hooks(
    raw: Any,
) -> tuple[tuple[str, ...], dict[str, tuple[str | int, ...]], dict[str, ModelLabelArgs]]:
    """(every hook's name, the declared callable arguments of the hooks a table declares, the label
    arguments of the hooks a table gives them)."""
    names: list[str] = []
    callables: dict[str, tuple[str | int, ...]] = {}
    labels: dict[str, ModelLabelArgs] = {}
    for entry in raw if isinstance(raw, list) else as_tuple(raw):
        if not isinstance(entry, dict):
            names.append(str(entry))
            continue
        name = str(entry["name"])
        names.append(name)
        callables[name] = tuple(entry["callables"])
        if "app_label" in entry:
            labels[name] = ModelLabelArgs(tuple(entry["app_label"]), tuple(entry["model_name"]))
    return tuple(names), callables, labels


@dataclass(frozen=True)
class DjangoPackConfig:
    """Where the Django facts of one repo live.

    `settings_modules` are dotted modules or fnmatch globs (`proj.settings.*`), read in order.
    `settings_proxies` map `<name>.X` to the setting `<prefix>X`; `setting_name_helpers` map a
    call `<name>("A", "B")` to the setting `<prefix>A_B` (both only in migration keys and FK targets).
    `hooks` are qualified names of functions that install a callback; a call or decorator that
    resolves to one becomes an `installs` edge. A hook given as a table names the arguments that
    hand it a callable (`hook_callables`); the others are data. A hook given by name alone may
    take a callable in any argument. A table's `app_label` and `model_name` name the two arguments
    that name a model by its Django label (`hook_model_labels`). `receiver_decorators` are
    functions that register their decorated function as a signal receiver, like Django's own
    `receiver`. `scan_roots` are
    the module prefixes whose files the pack reads for models, uses, signals and installs; empty
    means the top-level packages of the first-party INSTALLED_APPS, so first-party tooling that
    is no Django code stays out.
    """

    settings_modules: tuple[str, ...] = ()
    routing: DatabaseRouting | None = None
    settings_proxies: tuple[SettingsProxy, ...] = ()
    setting_name_helpers: tuple[SettingsProxy, ...] = ()
    hooks: tuple[str, ...] = ()
    hook_callables: Mapping[str, tuple[str | int, ...]] = field(default_factory=dict)
    hook_model_labels: Mapping[str, ModelLabelArgs] = field(default_factory=dict)
    receiver_decorators: tuple[str, ...] = DEFAULT_RECEIVER_DECORATORS
    signal_bases: tuple[str, ...] = DEFAULT_SIGNAL_BASES
    scan_roots: tuple[str, ...] = ()

    @classmethod
    def from_section(cls, section: Mapping[str, Any]) -> DjangoPackConfig:
        """The `[django]` table; `settings` may also be a table with `module` and `variants`."""
        settings = section.get("settings", ())
        if isinstance(settings, Mapping):
            settings = [settings.get("module", ""), *settings.get("variants", {}).values()]
        routing = None
        if section.get("db_routing"):
            routing = DatabaseRouting(Path(section["db_routing"]), section.get("db_alias_template", "{database}"))
        hooks, hook_callables, hook_model_labels = read_hooks(section.get("hooks"))
        return cls(
            settings_modules=as_tuple(settings),
            routing=routing,
            settings_proxies=tuple(SettingsProxy(k, v) for k, v in section.get("settings_proxies", {}).items()),
            setting_name_helpers=tuple(SettingsProxy(k, v) for k, v in section.get("setting_name_helpers", {}).items()),
            hooks=hooks,
            hook_callables=hook_callables,
            hook_model_labels=hook_model_labels,
            receiver_decorators=as_tuple(section.get("receiver_decorators")) or DEFAULT_RECEIVER_DECORATORS,
            signal_bases=as_tuple(section.get("signal_bases")) or DEFAULT_SIGNAL_BASES,
            scan_roots=as_tuple(section.get("scan_roots")),
        )
