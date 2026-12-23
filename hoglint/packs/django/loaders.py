"""`loads` edges: modules Django or Celery imports by name, which no import in the repo shows.

Django imports every installed app, its AppConfig module and its `models` module at setup, and
the admin app imports each app's `admin` module. Celery's `autodiscover_tasks()` imports each
app's `tasks` module when the worker starts (shape `tasks`). What an `admin` or a task module
imports at module level runs with it: those import edges get the `autodiscovered` attr
(`autodiscovered = "admin"`, `autodiscovered = "tasks"`).
"""

from __future__ import annotations

from typing import Any

from hoglint.core.postings import Scopes, indexed, matching, party
from hoglint.core.records import NO_CONST, const_of
from hoglint.core.sites import MODULE_SCOPE, FileScope
from hoglint.model import LANGUAGE_PYTHON, Context, Edge, EntityId, Resolution, Site
from hoglint.packs.django.apps import INSTALLED_APPS, AppRegistry, InstalledApp
from hoglint.plugins import PackReader, Refinement

LOADS_PRODUCER = "django.loaders@1"
AUTODISCOVERED_PRODUCER = "django.autodiscovered@1"
AUTODISCOVERED = "autodiscovered"
ADMIN = "admin"
IMPORT = "import"
POPULATE = "django.apps.registry.Apps.populate"
AUTODISCOVER = "django.utils.module_loading.autodiscover_modules"
ADMIN_APP = "django.contrib.admin"
TASKS = "tasks"
AUTODISCOVER_TASKS = "autodiscover_tasks"
MENTIONS = "mentions"
CELERY_AUTODISCOVER = "celery.app.base.Celery.autodiscover_tasks"
PROD = frozenset({Context.PROD})


class AppLoads:
    def __init__(self, reader: PackReader, apps: AppRegistry) -> None:
        self.reader = reader
        self.apps = apps

    def settings_site(self) -> Site:
        """Where INSTALLED_APPS is first assigned; the edges start there."""
        for module in self.apps.settings_modules:
            record = self.reader.tables.record(module) or {}
            for row in record.get("assigns", ()):
                if row["s"] == -1 and INSTALLED_APPS in row["t"]:
                    return Site(record["path"], module, "<module>", row["l"], row["c"])
        return Site("", "", "<module>", 0)

    def edge(self, site: Site, app: InstalledApp, module: str, role: str, loader: str) -> Edge:
        exists = self.reader.index.exists(module)
        resolution = self.reader.first_party.resolution(app.name) if exists else Resolution.UNRESOLVED
        targets = (EntityId(LANGUAGE_PYTHON, module),) if exists else ()
        return Edge(
            kind="loads",
            site=site,
            surface=app.entry if role == "app" else module,
            targets=targets,
            resolution=resolution,
            contexts=PROD,
            producer=LOADS_PRODUCER,
            shape=role,
            attrs=(("loader", loader), ("app", app.label)),
        )

    def produce(self) -> list[Edge]:
        site = self.settings_site()
        admin = any(app.name == ADMIN_APP for app in self.apps.apps)
        out: list[Edge] = []
        for app in self.apps.apps:
            out.append(self.edge(site, app, app.name, "app", POPULATE))
            if app.config is not None:
                out.append(self.edge(site, app, app.config.rpartition(".")[0], "config", POPULATE))
            for role, loader, wanted in (("models", POPULATE, True), (ADMIN, AUTODISCOVER, admin)):
                module = f"{app.name}.{role}"
                if wanted and self.reader.index.exists(module):
                    out.append(self.edge(site, app, module, role, loader))
        return out


class TaskLoads:
    """`loads` edges (shape `tasks`) of each call of a method named `autodiscover_tasks`, Celery's
    task autodiscovery. With no package list, or None, Celery's Django fix-up imports
    `<app>.<related_name>` for each installed app's name; `related_name` defaults to `tasks`, and
    None or "" imports the app's package itself. An app without that module is skipped, as Celery
    skips it, and so is a namespace package, whose import runs no code.

    A package list, a related_name that is not one literal module name, or an installed app whose
    name hoglint cannot read makes one unresolved edge: which modules the call loads is unknown,
    never none. A call's facts keep no string inside a list, so even a literal package list is
    unknown. A dotted related_name is unknown too: Celery runs each package on the way to it.
    So is the method named anywhere but as a call's callee (`f = app.autodiscover_tasks`,
    `getattr(app, "autodiscover_tasks")`, `partial(app.autodiscover_tasks)`): the call it makes
    is out of sight. So is an import of a function by that name (`from celery.loaders.base import
    autodiscover_tasks as adt`). Every first-party file is read, since the module that makes the Celery app
    is often no installed app (`proj/celery.py`)."""

    def __init__(self, reader: PackReader, apps: AppRegistry) -> None:
        self.reader = reader
        self.apps = apps

    def files(self) -> list[FileScope]:
        return party(self.reader)

    @staticmethod
    def argument(args: list, kws: list, position: int, name: str) -> tuple[bool, object]:
        """(whether the call passes it, its value). A `*args` or `**kwargs` may pass it: unknown."""
        starred = any(isinstance(arg, dict) and ("star" in arg or arg.get("o") == "Starred") for arg in args)
        if starred or any(key is None for key, _ in kws):
            return True, NO_CONST
        if len(args) > position:
            return True, args[position]
        for key, value in kws:
            if key == name:
                return True, value
        return False, None

    def packages(self, args: list, kws: list) -> list[str] | None:
        """The installed apps' names when the call leaves the packages to the Django fix-up, else
        None: hoglint cannot read a package list, or the name of an installed app."""
        given, value = self.argument(args, kws, 0, "packages")
        if given and value is not None:
            return None
        if not all(app.name_read for app in self.apps.apps):
            return None
        return [app.name for app in self.apps.apps]

    def related_name(self, args: list, kws: list) -> str | None:
        """The module name to import under each package, "" for the package itself; None when the
        call does not say it as one literal module name."""
        given, value = self.argument(args, kws, 1, "related_name")
        if not given:
            return TASKS
        found = const_of(value)
        if found is None:
            return ""
        return found if isinstance(found, str) and "." not in found else None

    def module(self, package: str, related_name: str) -> str | None:
        """The module Celery imports for one package, when it has a file."""
        module = f"{package}.{related_name}" if related_name else package
        return module if self.reader.index.is_file_module(module) else None

    def edge(self, site: Site, contexts: frozenset[Context], surface: str, module: str | None) -> Edge:
        """The edge to one task module; with no module, the edge of a call hoglint cannot read."""
        targets = (EntityId(LANGUAGE_PYTHON, module),) if module is not None else ()
        resolution = self.reader.first_party.resolution(module) if module is not None else Resolution.UNRESOLVED
        return Edge(
            kind="loads",
            site=site,
            surface=surface,
            targets=targets,
            resolution=resolution,
            contexts=contexts,
            producer=LOADS_PRODUCER,
            shape=TASKS,
            attrs=(("loader", CELERY_AUTODISCOVER),),
        )

    def mentions(self, files: list[FileScope]) -> list[Edge]:
        """The unread edge of each place the method is named anywhere but as a call's callee."""
        out: list[Edge] = []
        if isinstance(files, Scopes) and not self.reader.tracer.keeps():
            query: Any = self.reader
            ids = query.queries.link.files_with_rows(MENTIONS)
            files = files.ordered(files.by_file[i] for i in ids if i in files.by_file)
        for scope in files:
            if not self.reader.has_rows(scope, MENTIONS):
                continue
            for at_scope, _, line, column, flags, name in self.reader.rows(scope, MENTIONS):
                if name == AUTODISCOVER_TASKS:
                    site = scope.site(at_scope, line, column)
                    out.append(self.edge(site, scope.contexts(flags, at_scope), name, None))
        return out

    def imports(self, files: list[FileScope]) -> list[Edge]:
        """The unread edge of each import of a function named `autodiscover_tasks`: Celery's
        module function takes the package list, and an alias hides its calls."""
        paths = indexed(files).keys()
        out: list[Edge] = []
        for scope, row in self.reader.importing([AUTODISCOVER_TASKS]):
            if scope.path in paths:
                at_scope, line, column, flags = row[0], row[1], row[2], row[3]
                site = scope.site(at_scope, line, column)
                out.append(self.edge(site, scope.contexts(flags, at_scope), AUTODISCOVER_TASKS, None))
        return out

    def produce(self, files: list[FileScope] | None = None) -> list[Edge]:
        if files is None:
            files = self.files()
        out = [*self.mentions(files), *self.imports(files)]
        for scope, rows in self.reader.calls_named(files, "calls", (AUTODISCOVER_TASKS,)):
            for at_scope, _, line, column, flags, callee, args, kws, *_ in rows:
                site = scope.site(at_scope, line, column)
                contexts = scope.contexts(flags, at_scope)
                packages = self.packages(args, kws)
                related_name = self.related_name(args, kws)
                if packages is None or related_name is None:
                    out.append(self.edge(site, contexts, callee, None))
                    continue
                found = (self.module(package, related_name) for package in packages)
                modules = sorted({module for module in found if module is not None})
                out.extend(self.edge(site, contexts, module, module) for module in modules)
        return out


class AutodiscoveredImports:
    """Refines the module-level import edges of each module that a loader imports by name: each
    installed app's `admin` module, which the admin app imports, and each task module Celery's
    autodiscovery imports. An import inside a function of it runs later, if ever."""

    def __init__(self, reader: PackReader, apps: AppRegistry, task_modules: set[str]) -> None:
        self.reader = reader
        self.apps = apps
        self.task_modules = task_modules

    def loaded_modules(self) -> dict[str, str]:
        """module -> the loader that imports it (`admin` or `tasks`)."""
        out: dict[str, str] = {}
        if any(app.name == ADMIN_APP for app in self.apps.apps):
            out.update((f"{app.name}.{ADMIN}", ADMIN) for app in self.apps.apps)
        for module in sorted(self.task_modules):
            out.setdefault(module, TASKS)
        return out

    def produce(self) -> list[Refinement]:
        """An import counts when its surface ends in the last name of a module one of the loaded
        modules imports."""
        loaded = self.loaded_modules()
        files = matching(self.reader.files, loaded)
        names: set[str] = set()
        for scope in files:
            names.update(module.rpartition(".")[2] for module in self.reader.imported_modules(scope))
        return [
            Refinement(edge.handle, attrs=((AUTODISCOVERED, loaded[edge.site.module]),))
            for edge in (self.reader.edges_in(IMPORT, files) if names else ())
            if edge.surface.rpartition(".")[2] in names and edge.site.scope == MODULE_SCOPE
        ]
