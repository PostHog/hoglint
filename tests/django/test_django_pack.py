from __future__ import annotations

from pathlib import Path

import pytest

import orjson
from core.support import (
    assign_row as assign,
    class_def,
    func_def,
    import_row as import_from,
)
from django_facts import FIRST_PARTY, FactRepo
from hoglint.constants import statement_flags
from hoglint.core.config import CoreConfig
from hoglint.ledger.cache import RunStores
from hoglint.model import Resolution
from hoglint.packs.django.apps import AppReader
from hoglint.packs.django.config import DatabaseRouting, DjangoPackConfig
from hoglint.packs.django.migrations import SUMMARY_CODE, AliasProjection, MigrationReader, SummaryCache
from hoglint.packs.django.pack import MODEL_KINDS
from hoglint.plugins import PackServices
from hoglint.source import DirectoryPackStore

# The extractor's statement flags, from the built engine: a missing one fails collection here.
FUNC = statement_flags()["FUNC"]

RECEIVERS = {
    "shop/receivers.py": {
        "imports": [
            import_from("django.dispatch.dispatcher", "receiver"),
            import_from("django.db.models.signals", "post_save", line=2),
            import_from("shop.models", "Order", line=3),
        ],
        "defs": [
            func_def("on_order", 5, dec=[{"call": "receiver", "args": ["post_save"], "kw": [["sender", "Order"]]}]),
            func_def(
                "on_label",
                7,
                dec=[{"call": "receiver", "args": ["post_save"], "kw": [["sender", {"s": "shop.Order"}]]}],
            ),
            func_def("on_any", 9, dec=[{"call": "receiver", "args": ["post_save"]}]),
            func_def(
                "on_variable", 11, dec=[{"call": "receiver", "args": ["post_save"], "kw": [["sender", {"o": "Call"}]]}]
            ),
        ],
    }
}

HOOKS = {
    "billing/hooks.py": {"defs": [func_def("register_refund_hook", 1), class_def("register_payload", [], 2)]},
    "shop/wiring.py": {
        "imports": [
            import_from("billing.hooks", "register_refund_hook", scope=0, flags=FUNC, line=2),
            import_from("billing.hooks", "register_payload", scope=0, flags=FUNC, line=2),
        ],
        "defs": [
            func_def("wire", 1),
            func_def("handler", 7, dec=[{"call": "register_refund_hook", "args": []}]),
        ],
        "callees": [
            [0, -1, "register_refund_hook", 1, 3, 4],
            [0, -1, "self.registry.register_refund_hook", 1, 4, 4],
            [0, -1, "register_payload", 1, 5, 4],
            [-1, 1, "register_refund_hook", 1, 6, 1],
        ],
    },
    "shop/aliased.py": {
        "imports": [[-1, 1, 0, 0, "billing.hooks", 0, "register_refund_hook", "add_hook"]],
        "defs": [func_def("wire_aliased", 2), func_def("on_refund", 4, dec=[{"call": "add_hook", "args": []}])],
        "callees": [[0, -1, "add_hook", 1, 3, 4], [-1, 1, "add_hook", 1, 4, 1]],
    },
}


def test_reverse_accessor_owner_is_the_defining_module_and_sealed_relations_add_none() -> None:
    graph = FactRepo().graph()

    accessors = graph.by_kind("reverse-accessor")
    relations = {e.attr("field"): e for e in graph.by_kind("relation")}

    assert [(e.site.module, e.surface, str(e.target), e.attr("model_label")) for e in accessors] == [
        ("billing.models", "invoice_set", "shop.models.Order", "legacy_billing.Invoice")
    ]
    assert relations["hidden_order"].attr("sealed") == "true"
    assert graph.failed_producers == {}


def test_installed_app_without_facts_is_a_gap_and_the_rest_still_loads() -> None:
    graph = FactRepo().graph()

    ghost = graph.symbols["ghost"]
    assert (ghost["kind"], ghost["label"], ghost["known"]) == ("django-app", "ghost", "false")
    assert graph.symbols["shop.models.Order"]["label"] == "shop.Order"
    assert [e.resolution for e in graph.by_kind("loads") if e.attr("app") == "ghost"] == [Resolution.UNRESOLVED]


def test_signal_edges_resolve_senders_place_a_senderless_receiver_at_its_signal() -> None:
    graph = FactRepo(RECEIVERS).graph()

    edges = {e.site.scope: e for e in graph.by_kind("signal")}

    assert {scope: (str(e.target), e.resolution, e.attr("reason")) for scope, e in edges.items()} == {
        "on_order": ("shop.models.Order", Resolution.RESOLVED, ""),
        "on_label": ("shop.models.Order", Resolution.RESOLVED, ""),
        "on_any": ("django.db.models.signals.post_save", Resolution.EXTERNAL, "no-sender"),
        "on_variable": ("None", Resolution.UNRESOLVED, "variable-sender"),
    }
    assert {e.attr("signal") for e in edges.values()} == {"django.db.models.signals.post_save"}


def connect_call(line: int, callee: str, kws: list) -> list:
    """A module-level `calls` row: `<callee>(on_order, **kws)`."""
    return [-1, -1, line, 0, 0, callee, ["on_order"], kws]


CONNECTS = {
    "shop/wiring.py": {
        "imports": [
            import_from("django.db.models", "signals"),
            import_from("django.db.models.signals", "post_save", line=2),
            import_from("shop.models", "Order", line=3),
        ],
        "defs": [func_def("on_order", 4)],
        "calls": [
            connect_call(6, "post_save.connect", [["sender", "Order"]]),
            connect_call(7, "?.connect", [["sender", "Order"]]),  # getattr(signals, "post_save").connect
            connect_call(8, "unbound.connect", []),  # a name nothing binds
            connect_call(9, "Order.connect", []),  # a name that is no signal
        ],
    },
    "shop/drivers.py": {
        "imports": [import_from("shop.models", "Order")],
        "defs": [func_def("on_order", 2)],
        "calls": [connect_call(3, "?.connect", []), connect_call(4, "unbound.connect", [])],
    },
}


def test_a_connect_on_what_may_be_a_signal_but_names_none_is_unresolved() -> None:
    """In a file that imports signals, a `.connect` on an expression or on a name that resolves to
    nothing may be a signal's: an unresolved edge, so the rules that read it go incomplete. A name
    that resolves to something else is no signal, and a file that imports no signals connects a
    driver or a client."""
    graph = FactRepo(CONNECTS).graph()

    edges = sorted(
        (e.site.path, e.site.line, e.attr("signal"), e.surface, e.resolution, e.attr("reason"))
        for e in graph.by_kind("signal")
    )

    assert edges == [
        ("shop/wiring.py", 6, "django.db.models.signals.post_save", "Order", Resolution.RESOLVED, ""),
        ("shop/wiring.py", 7, "?", "<expression>", Resolution.UNRESOLVED, "unknown-signal"),
        ("shop/wiring.py", 8, "?", "unbound", Resolution.UNRESOLVED, "unknown-signal"),
    ]
    assert graph.failed_producers == {}


def call_row(line: int, callee: str, args: list, kws: list) -> list:
    return [-1, -1, line, 0, 0, callee, args, kws]


RECEIVERLESS = {
    "shop/jobs.py": {
        "imports": [
            import_from("shop.dispatch", "route"),
            import_from("django.db.models.signals", "post_save", line=2),
            import_from("shop.models", "Order", line=3),
        ],
        "defs": [func_def("on_order", 4)],
        "calls": [
            call_row(6, "self.reader.connect", [], []),
            call_row(7, "self.reader.connect", [], [["sender", "Order"]]),
            call_row(8, "self.handlers.connect", [{"o": "Starred"}], []),
            call_row(9, "self.options.connect", [], [[None, "options"]]),
            call_row(10, "self.hub.connect", [], [["receiver", "on_order"]]),
            call_row(11, "post_save.connect", ["on_order"], []),
            call_row(12, "post_save.connect", [], [["receiver", "on_order"]]),
        ],
        "callees": [
            [-1, -1, "self.reader.connect", 2, 6, 0],
            [-1, -1, "self.handlers.connect", 1, 8, 0],
            [-1, -1, "self.options.connect", 1, 9, 0],
            [-1, -1, "self.hub.connect", 1, 10, 0],
            [-1, -1, "post_save.connect", 2, 11, 0],
            [-1, -1, "self.client.connect", 1, 13, 0],  # no call facts: its arguments are unknown
        ],
    },
}


def test_a_connect_that_hands_no_receiver_is_no_signal_connect() -> None:
    """`Signal.connect` takes a receiver, so a `.connect` with no positional argument, no
    `receiver=` and no `*`/`**` is another library's, even in a file that imports a `dispatch`
    module. One that may hand a receiver, or whose arguments are unknown, stays unresolved."""
    graph = FactRepo(RECEIVERLESS).graph()

    edges = sorted(
        (e.site.line, e.attr("signal"), e.surface, e.resolution, e.attr("reason")) for e in graph.by_kind("signal")
    )

    post_save = "django.db.models.signals.post_save"
    assert edges == [
        (8, "?", "self.handlers", Resolution.UNRESOLVED, "unknown-signal"),
        (9, "?", "self.options", Resolution.UNRESOLVED, "unknown-signal"),
        (10, "?", "self.hub", Resolution.UNRESOLVED, "unknown-signal"),
        (11, post_save, post_save, Resolution.EXTERNAL, "no-sender"),
        (12, post_save, post_save, Resolution.EXTERNAL, "no-sender"),
        (13, "?", "self.client", Resolution.UNRESOLVED, "unknown-signal"),
    ]
    assert graph.failed_producers == {}


def setting_string(line: int, value: str, up: str) -> list:
    return [-1, -1, line, 0, 0, value, "", up]


SETTINGS = {
    "proj/settings.py": {
        "assigns": [
            assign("INSTALLED_APPS", {"list": [{"s": "shop"}, {"s": "billing"}, {"s": "ghost"}]}, 1),
            assign("_EXTRA", {"o": "IfExp"}, 2),
            assign("MIDDLEWARE", {"list": [{"s": "billing.models.Invoice"}, {"star": "_EXTRA"}]}, 3),
            assign("_TWICE", {"list": [{"s": "shop.models"}]}, 5),
            assign("A", {"list": [{"star": "_TWICE"}]}, 6),
            assign("B", {"bin": "+", "l": "_TWICE", "r": {"list": []}}, 7),
            {"s": -1, "l": 9, "c": 0, "op": "=", "t": [{"i": {"s": "default"}, "sub": "CACHES"}], "v": {"dict": []}},
        ],
        "strs": [
            setting_string(2, "shop.models.Order", "elt:list ifexp:body assign:_EXTRA"),
            setting_string(3, "billing.models.Invoice", "elt:list assign:MIDDLEWARE"),
            setting_string(4, "shop.apps.ShopConfig", "arg:1:MIDDLEWARE.insert expr"),
            setting_string(5, "shop.models", "elt:list assign:_TWICE"),
            setting_string(8, "shop.apps", "elt:list dict:val:DEFAULT_AUTHENTICATION_CLASSES assign:REST_FRAMEWORK"),
            setting_string(9, "shop.models.Order", "dict:val:h assign:[]"),
            setting_string(10, "billing.models", "arg:0:?.append expr"),
            setting_string(11, "shop.apps.ShopConfig", "dict:val dict:val:filters assign:LOGGING"),
            setting_string(12, "billing.models.Invoice", "cmp:left if-test"),
            setting_string(13, "shop.apps.ShopConfig", "arg:0:MIDDLEWARE.index assign:at"),
            setting_string(14, "shop.models.Order", "arg:1:env.str assign:SESSION_ENGINE"),
        ],
    }
}


def test_a_settings_string_carries_its_setting_or_says_it_cannot_tell() -> None:
    graph = FactRepo(SETTINGS).graph()

    found = {
        e.site.line: e.attr("setting") or (f"unknown:{e.attr('unknown')}" if e.attr("unknown") else "none")
        for e in graph.by_kind("dotted-path")
        if e.site.module == "proj.settings"
    }

    assert found == {
        2: "MIDDLEWARE",
        3: "MIDDLEWARE",
        4: "MIDDLEWARE",
        5: "unknown:setting",
        8: "REST_FRAMEWORK.DEFAULT_AUTHENTICATION_CLASSES",
        9: "CACHES.default.h",
        10: "unknown:setting",
        11: "LOGGING.filters",
        12: "none",
        13: "MIDDLEWARE",
        14: "SESSION_ENGINE",
    }


def test_installs_edges_see_imports_only_where_they_are_bound_follow_aliases_and_skip_class_hooks() -> None:
    graph = FactRepo(HOOKS).graph(hooks=("billing.hooks.register_refund_hook", "billing.hooks.register_payload"))

    edges = sorted(
        (e.site.scope, e.attr("form"), str(e.target), e.resolution, e.attr("callback"))
        for e in graph.by_kind("installs")
    )

    assert edges == [
        ("handler", "decorator", "None", Resolution.UNRESOLVED, "shop.wiring.handler"),
        ("on_refund", "decorator", "billing.hooks.register_refund_hook", Resolution.RESOLVED, "shop.aliased.on_refund"),
        ("wire", "call", "None", Resolution.UNRESOLVED, ""),
        ("wire", "call", "billing.hooks.register_refund_hook", Resolution.RESOLVED, ""),
        ("wire_aliased", "call", "billing.hooks.register_refund_hook", Resolution.RESOLVED, ""),
    ]


INHERITED_READY = {
    "shop/base.py": {
        "imports": [
            import_from("django.apps.config", "AppConfig"),
            import_from("shop.models", "Order", scope=1, flags=FUNC, line=4),
            import_from("billing.models", "Invoice", scope=2, flags=FUNC, line=6),
        ],
        "defs": [class_def("ShopBase", ["AppConfig"], 2), func_def("ready", 3, scope=0), func_def("later", 5, scope=1)],
    },
    "shop/apps.py": {
        "imports": [import_from("shop.base", "ShopBase")],
        "defs": [class_def("ShopConfig", ["ShopBase"], 2)],
        "assigns": [assign("name", {"s": "shop"}, 3, scope=0, flags=8)],
    },
}


def test_imports_in_the_ready_body_django_runs_are_app_setup_and_a_callback_s_are_not() -> None:
    graph = FactRepo(INHERITED_READY).graph()

    marked = sorted((e.site.scope, e.surface) for e in graph.by_kind("import") if e.attr("app_setup") == "ready")

    assert marked == [("ShopBase.ready", "shop.models.Order")]


ADMIN_APPS = {
    "proj/settings.py": {
        "assigns": [
            assign("INSTALLED_APPS", {"list": [{"s": "django.contrib.admin"}, {"s": "shop"}, {"s": "billing"}]}, 1)
        ]
    },
    "shop/admin.py": {
        "imports": [
            import_from("shop.models", "Order"),
            import_from("billing.models", "Invoice", line=2),
            import_from("shop.reports", "export", scope=0, flags=FUNC, line=4),
        ],
        "defs": [func_def("later", 3)],
    },
    "billing/helpers.py": {"imports": [import_from("shop.models", "Order")]},
}


def test_imports_at_module_level_of_an_autodiscovered_admin_module_are_marked_and_others_are_not() -> None:
    graph = FactRepo(ADMIN_APPS).graph()

    marked = sorted(
        (e.site.path, e.site.scope, e.surface) for e in graph.by_kind("import") if e.attr("autodiscovered") == "admin"
    )

    assert marked == [
        ("shop/admin.py", "<module>", "billing.models.Invoice"),
        ("shop/admin.py", "<module>", "shop.models.Order"),
    ]


def autodiscover_call(line: int, args: list, kws: list) -> list:
    return [-1, -1, line, 0, 0, "app.autodiscover_tasks", args, kws]


TASK_APPS = {
    "proj/celery.py": {"calls": [autodiscover_call(4, [], [])]},
    "proj/worker.py": {
        "calls": [
            autodiscover_call(1, [], [["related_name", {"s": "jobs"}]]),
            autodiscover_call(2, [None], [["related_name", None]]),
        ]
    },
    "shop/tasks.py": {
        "imports": [
            import_from("shop.models", "Order"),
            import_from("billing.models", "Invoice", scope=0, flags=FUNC, line=4),
        ],
        "defs": [func_def("later", 3)],
    },
    "billing/jobs.py": {},
}


def test_celery_autodiscovery_loads_each_task_module_and_marks_its_module_level_imports() -> None:
    graph = FactRepo(TASK_APPS).graph()

    loads = sorted((e.site.path, e.site.line, str(e.target)) for e in graph.by_kind("loads") if e.shape == "tasks")
    marked = sorted((e.site.path, e.surface) for e in graph.by_kind("import") if e.attr("autodiscovered") == "tasks")

    # Each installed app's module that exists (`ghost` has none); `related_name=None` imports the
    # app's package itself.
    assert loads == [
        ("proj/celery.py", 4, "shop.tasks"),
        ("proj/worker.py", 1, "billing.jobs"),
        ("proj/worker.py", 2, "billing"),
        ("proj/worker.py", 2, "shop"),
    ]
    assert marked == [("shop/tasks.py", "shop.models.Order")]
    assert graph.failed_producers == {}


@pytest.mark.parametrize(
    "record",
    [
        {"calls": [autodiscover_call(4, [{"o": "List"}], [])]},
        {"calls": [autodiscover_call(4, ["discovered"], [])]},
        {"calls": [autodiscover_call(4, [{"o": "Lambda"}], [])]},
        {"calls": [autodiscover_call(4, [], [["related_name", "name"]])]},
        {"calls": [autodiscover_call(4, [], [[None, "options"]])]},
        # Celery runs `jobs/__init__.py` on the way to `jobs.periodic`.
        {"calls": [autodiscover_call(4, [], [["related_name", {"s": "jobs.periodic"}]])]},
        # `discover = app.autodiscover_tasks`, `getattr(app, "autodiscover_tasks")`: no call row names it.
        {"mentions": [[-1, -1, 4, 11, 0, "autodiscover_tasks"]]},
        # `from celery.loaders.base import autodiscover_tasks as adt`: its calls name `adt`.
        {"imports": [import_from("celery.loaders.base", "autodiscover_tasks", line=4)]},
    ],
)
def test_a_celery_autodiscovery_hoglint_cannot_read_fails_the_loads(record: dict) -> None:
    graph = FactRepo({"proj/celery.py": record}).graph()

    unread = [e for e in graph.by_kind("loads") if e.shape == "tasks"]

    assert [(e.site.line, e.resolution) for e in unread] == [(4, Resolution.UNRESOLVED)]
    assert "proj/celery.py:4" in graph.failed_producers["django.loaders@1"].reason


IN_CLASS = 8
UNDER_IF = 16
BASE_CONFIG = {
    "proj/base.py": {
        "imports": [import_from("django.apps.config", "AppConfig")],
        "defs": [class_def("BaseConfig", ["AppConfig"], 2)],
        "assigns": [assign("name", {"s": "shop"}, 3, scope=0, flags=IN_CLASS)],
    }
}


def shop_config(*assigns: dict, base: str = "AppConfig") -> dict[str, dict]:
    """`shop/apps.py` with one AppConfig class `ShopConfig` (scope 0) of `base` and these rows."""
    module = "proj.base" if base == "BaseConfig" else "django.apps.config"
    return {
        "shop/apps.py": {
            "imports": [import_from(module, base)],
            "defs": [class_def("ShopConfig", [base], 2)],
            "assigns": list(assigns),
        }
    }


@pytest.mark.parametrize(
    "files",
    [
        pytest.param(shop_config(assign("name", {"call": "package_name"}, 3, scope=0, flags=IN_CLASS)), id="computed"),
        pytest.param(
            shop_config(
                assign("name", {"s": "shop"}, 3, scope=0, flags=IN_CLASS),
                assign("name", "NAME", 4, scope=0, flags=IN_CLASS),
            ),
            id="literal-then-computed",
        ),
        pytest.param(
            shop_config(
                assign("name", {"s": "sh"}, 3, scope=0, flags=IN_CLASS),
                {**assign("name", {"s": "op"}, 4, scope=0, flags=IN_CLASS), "op": "+="},
            ),
            id="augmented",
        ),
        pytest.param(
            {
                **BASE_CONFIG,
                **shop_config(assign("name", "NAME", 4, scope=0, flags=IN_CLASS | UNDER_IF), base="BaseConfig"),
            },
            id="under-if-over-a-base",
        ),
        pytest.param(
            {
                **BASE_CONFIG,
                **shop_config(
                    {
                        **assign("name", {"tuple": ["NAME", {"s": "shop"}]}, 3, scope=0, flags=IN_CLASS),
                        "t": [{"tuple": ["name", "label"]}],
                    },
                    base="BaseConfig",
                ),
            },
            id="unpacked-over-a-base",
        ),
        pytest.param(
            shop_config(
                assign("name", {"s": "shop"}, 3, scope=0, flags=IN_CLASS), assign("ShopConfig.name", "NAME", 5)
            ),
            id="stored-after-the-class",
        ),
    ],
)
def test_an_app_name_hoglint_cannot_read_fails_the_loads(files: dict[str, dict]) -> None:
    """Celery and the admin app import `<app name>.tasks` and `<app name>.admin`; with `name` set by
    anything but one constant in the class body, the entry `shop` need not be the app's package."""
    graph = FactRepo(files, TASK_APPS).graph()

    reason = graph.failed_producers["django.loaders@1"].reason

    assert "1 installed apps have a name hoglint cannot read, first shop" in reason
    assert "proj/celery.py:4" in reason


def test_a_class_entry_hoglint_cannot_show_is_an_app_config_fails_the_loads() -> None:
    """Django imports the app by the class's `name`; with the base unresolved, that is unknown."""
    settings = assign("INSTALLED_APPS", {"list": [{"s": "shop.apps.ShopConfig"}, {"s": "billing"}]}, 1)
    files = {"proj/settings.py": {"assigns": [settings]}, **shop_config(base="Unknown")}

    graph = FactRepo(files).graph()

    assert "first shop.apps.ShopConfig" in graph.failed_producers["django.loaders@1"].reason


def test_an_app_name_in_one_constant_assignment_reads_over_a_base() -> None:
    """A class's own literal `name` wins over its base's, and a store on another class is no binding."""
    files = {
        **BASE_CONFIG,
        **shop_config(
            assign("name", {"s": "shop"}, 3, scope=0, flags=IN_CLASS),
            assign("OtherConfig.name", "NAME", 5),
            base="BaseConfig",
        ),
    }
    graph = FactRepo(files, TASK_APPS).graph()

    loads = [str(e.target) for e in graph.by_kind("loads") if e.shape == "tasks" and e.site.path == "proj/celery.py"]

    assert loads == ["shop.tasks"]
    assert graph.failed_producers == {}


DICT_OF_FAMILIES = {"i": {"tuple": ["str", "Family"]}, "sub": "dict"}


def family_menu(family: object, assigns: list[dict]) -> dict[str, dict]:
    """A `Menu` whose `refund` calls a hook's name through `self.family` (typed by `family` and
    `assigns`) and through `self.made` (never typed), and whose static `loose` does the same."""
    return {
        "billing/hooks.py": HOOKS["billing/hooks.py"],
        "shop/menus.py": {
            "defs": [
                class_def("Family", [], 1),
                class_def("Other", [], 2),
                class_def("Menu", [], 4),
                func_def(
                    "__init__",
                    5,
                    scope=2,
                    params=[["self", "a"], ["kind", "a"]],
                    attrs=[[6, "family", family], [7, "made", {"call": "make_family"}]],
                ),
                func_def("refund", 8, scope=2, params=[["self", "a"]]),
                func_def("loose", 11, scope=2, params=[["self", "a"]], dec=["staticmethod"]),
            ],
            "assigns": assigns,
            "callees": [
                [4, -1, "self.family.register_refund_hook", 1, 9, 8],
                [4, -1, "self.made.register_refund_hook", 1, 10, 8],
                [5, -1, "self.family.register_refund_hook", 1, 12, 8],
            ],
        },
    }


FAMILIES = {"i": "kind", "sub": "FAMILIES"}
ANNOTATED = {"s": -1, "l": 3, "c": 0, "op": ":", "t": ["FAMILIES"], "ann": DICT_OF_FAMILIES}
LITERAL = assign("FAMILIES", {"dict": [[{"s": "a"}, {"call": "Family"}], [{"s": "b"}, {"call": "Family"}]]}, 3)
MIXED = assign("FAMILIES", {"dict": [[{"s": "a"}, {"call": "Family"}], [{"s": "b"}, {"call": "Other"}]]}, 3)
IN_BODY = {"s": 2, "l": 4, "c": 0, "op": ":", "t": ["family"], "ann": "Family", "f": 8}


@pytest.mark.parametrize(
    ("family", "assigns", "typed"),
    [
        (FAMILIES, [ANNOTATED], True),
        (FAMILIES, [LITERAL], True),
        ({"o": "unspelled"}, [IN_BODY], True),
        ({"call": "Family"}, [], True),
        (FAMILIES, [MIXED], False),
        ({"call": "Family"}, [assign("family", {"call": "Other"}, 4, scope=2, flags=8)], False),
    ],
)
def test_a_call_through_an_attribute_the_class_types_is_no_hook_call(
    family: object, assigns: list, typed: bool
) -> None:
    graph = FactRepo(family_menu(family, assigns)).graph(hooks=("billing.hooks.register_refund_hook",))

    unresolved = sorted((e.site.scope, e.site.line) for e in graph.by_kind("installs"))

    typed_call = [] if typed else [("Menu.refund", 9)]
    assert unresolved == sorted([("Menu.loose", 12), ("Menu.refund", 10), *typed_call])
    assert {e.resolution for e in graph.by_kind("installs")} == {Resolution.UNRESOLVED}


@pytest.mark.parametrize(("scan_roots", "installs"), [((), 0), (("proj",), 3)])
def test_first_party_code_outside_the_installed_apps_is_read_only_when_configured(
    scan_roots: tuple[str, ...], installs: int
) -> None:
    tooling = {"billing/hooks.py": HOOKS["billing/hooks.py"], "proj/wiring.py": HOOKS["shop/wiring.py"]}
    graph = FactRepo(tooling).graph(hooks=("billing.hooks.register_refund_hook",), scan_roots=scan_roots)

    assert len([e for e in graph.by_kind("installs") if e.site.module == "proj.wiring"]) == installs


RECEIVER_LISTS = {
    "shop/receivers.py": {
        "imports": [
            import_from("django.dispatch.dispatcher", "receiver"),
            import_from("django.db.models.signals", "post_save", line=2),
            import_from("django.db.models.signals", "post_delete", line=2),
            import_from("shop.models", "Order", line=3),
        ],
        "defs": [
            func_def("on_opaque", 6, dec=[{"call": "receiver", "args": [{"o": "List"}], "kw": [["sender", "Order"]]}]),
            func_def(
                "on_literal",
                9,
                dec=[
                    {"call": "receiver", "args": [{"tuple": ["post_save", "post_delete"]}], "kw": [["sender", "Order"]]}
                ],
            ),
        ],
        "uses": [[-1, 0, "post_save", "", 1, 5, 11], [-1, 0, "post_delete", "", 1, 5, 22]],
    }
}


def test_receiver_on_a_list_of_signals_gives_one_edge_per_signal() -> None:
    graph = FactRepo(RECEIVER_LISTS).graph()

    edges = sorted((e.site.scope, e.attr("signal"), str(e.target)) for e in graph.by_kind("signal"))

    assert edges == [
        ("on_literal", "django.db.models.signals.post_delete", "shop.models.Order"),
        ("on_literal", "django.db.models.signals.post_save", "shop.models.Order"),
        ("on_opaque", "django.db.models.signals.post_delete", "shop.models.Order"),
        ("on_opaque", "django.db.models.signals.post_save", "shop.models.Order"),
    ]


TEAMS = {
    "shop/teams.py": {
        "imports": [
            import_from("django.db.models.base", "Model"),
            import_from("django.db.models.fields.related", "ManyToManyField"),
            import_from("django.contrib.auth.models", "Group"),
        ],
        "defs": [
            class_def("Team", ["Model"], 2),
            class_def("Staff", ["Group"], 4),
            class_def("Ledger", ["Model"], 6),
            class_def("Meta", [], 7, scope=2, flags=8),
            class_def("Entry", ["Ledger"], 9),
        ],
        "assigns": [
            assign("friends", {"call": "ManyToManyField", "args": [{"s": "Team"}]}, 3, scope=0, flags=8),
            assign("app_label", {"s": "books"}, 8, scope=3, flags=8),
        ],
    }
}


def test_relations_follow_django_for_m2m_to_own_name_concrete_parents_and_meta() -> None:
    graph = FactRepo(TEAMS).graph()

    relations = {(e.site.scope, e.attr("field")): e for e in graph.by_kind("relation")}
    accessors = {e.attr("field"): e.surface for e in graph.by_kind("reverse-accessor")}

    assert graph.failed_producers == {}
    assert relations[("Team", "friends")].attr("hidden") == "false"
    assert accessors["friends"] == "team_set"
    assert str(relations[("Staff", "group_ptr")].target) == "django.contrib.auth.models.Group"
    assert graph.symbols["shop.teams.Ledger"]["label"] == "books.Ledger"
    assert graph.symbols["shop.teams.Entry"]["label"] == "shop.Entry"


def test_a_model_that_cannot_be_read_is_an_unresolved_edge_and_the_others_still_count() -> None:
    broken = {
        "shop/teams.py": {
            **TEAMS["shop/teams.py"],
            "assigns": [{"s": 0, "c": 0, "op": "=", "t": ["friends"], "v": {"call": "ManyToManyField"}, "f": 8}],
        }
    }
    graph = FactRepo(broken).graph()

    failed = [e for e in graph.by_kind("relation") if e.attr("reason") == "producer-error"]

    assert graph.failed_producers == {}
    assert [(e.site.scope, e.resolution) for e in failed] == [("Team", Resolution.UNRESOLVED)]
    assert {e.attr("field") for e in graph.by_kind("relation")} >= {"order", "group_ptr"}


VIEWS = {
    "shop/views.py": {
        "imports": [import_from("shop.models", "Order"), import_from("billing.models", "Invoice", line=2)],
        "defs": [func_def("close", 3)],
        "refs": [
            [0, -1, 4, 9, 4, "Order", ".objects.filter()", "assign:qs"],
            [0, -1, 6, 9, 4, "Invoice", ".objects.filter()", "assign:qs"],
        ],
        "derived": [[0, -1, 5, 4, 4, "qs", ".update()", "expr", 0], [0, -1, 7, 4, 4, "qs", ".count()", "expr", 0]],
    }
}


def test_a_reassigned_local_hands_each_later_use_to_the_assignment_before_it() -> None:
    graph = FactRepo(VIEWS).graph()

    flow = {e.surface: e.attr("flow_shape") for e in graph.by_kind("reference") if e.site.module == "shop.views"}

    assert flow == {"shop.models.Order": "write(update)", "billing.models.Invoice": ""}


def test_finding_no_model_fails_the_model_producers_instead_of_reading_clean() -> None:
    no_models = {"shop/models.py": {"defs": [class_def("Order", [], 2)]}, "billing/models.py": {}}
    graph = FactRepo(no_models).graph()

    failed = {name: failure.reason for name, failure in graph.failed_producers.items()}

    assert failed["django.models@1"] == "NoModels: no first-party model found"
    assert failed["django.relations@1"] == "django.models@1 failed"
    assert "django.migrations@1" not in failed


def test_a_failed_migration_read_fails_the_symbols_that_carry_its_databases() -> None:
    graph = FactRepo().graph(routing=DatabaseRouting(Path("missing/db_routing.yaml")))

    failed = graph.failed_producers

    assert failed["django.migrations@1"].reason.startswith("FileNotFoundError")
    assert failed["django.symbols@1"].reason == "django.migrations@1 failed"
    assert failed["django.symbols@1"].kinds == MODEL_KINDS


def summary_cache(root: Path) -> SummaryCache:
    """The migration summaries in the packs' store under `root`, as a run opens it."""
    return SummaryCache(DirectoryPackStore(root, RunStores.of_environment()), SUMMARY_CODE)


def migration_parents(settings_value: str, cache: SummaryCache) -> list[str]:
    swappable = {"call": "swappable_dependency", "args": ["settings.AUTH_USER_MODEL"]}
    migrations = {
        "proj/settings.py": {
            "assigns": [
                assign("INSTALLED_APPS", {"list": [{"s": "shop"}, {"s": "billing"}]}, 1),
                assign("AUTH_USER_MODEL", {"s": settings_value}, 2),
            ]
        },
        "shop/migrations/__init__.py": {},
        "shop/migrations/0001_initial.py": {
            "defs": [class_def("Migration", [], 1)],
            "assigns": [assign("dependencies", {"list": [swappable]}, 2, scope=0, flags=8)],
        },
        "billing/migrations/__init__.py": {},
        "billing/migrations/0001_initial.py": {"defs": [class_def("Migration", [], 1)]},
    }
    snapshot = FactRepo(migrations).link(CoreConfig(first_party=FIRST_PARTY)).reader()
    config = DjangoPackConfig(settings_modules=("proj.settings",))
    reader = MigrationReader(snapshot, AppReader(snapshot).read(config), config, cache)
    graph = reader.read(AliasProjection(PackServices({}), None))
    edges = [f"{child[0]}.{child[1]} -> {parent[0]}.{parent[1]}" for child, parent in graph.graph.edges()]
    return edges + [f"unresolved {key[0]}.{key[1]}" for _, key in graph.graph.unresolved_keys]


def test_a_cached_migration_summary_reads_the_settings_of_each_run(tmp_path: Path) -> None:
    first = migration_parents("billing.Invoice", summary_cache(tmp_path))
    second = migration_parents("ghost.User", summary_cache(tmp_path))

    assert first == ["shop.0001_initial -> billing.0001_initial"]
    assert second == ["unresolved ghost.__first__"]


@pytest.mark.parametrize("fault", ["unreadable", "not a mapping", "entry of the wrong shape"])
def test_a_migration_summary_cache_that_cannot_be_used_changes_no_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fault: str
) -> None:
    expected = migration_parents("billing.Invoice", summary_cache(tmp_path / "healthy"))
    monkeypatch.setattr(RunStores, "warned", set())
    stored = next((tmp_path / "healthy").glob("migrations-*.json"))
    broken = tmp_path / "broken"
    broken.mkdir()
    cache_file = broken / stored.name
    if fault == "unreadable":
        cache_file.write_bytes(stored.read_bytes())
        cache_file.chmod(0o000)
    elif fault == "not a mapping":
        cache_file.write_bytes(orjson.dumps([1, 2]))
    else:
        cache_file.write_bytes(orjson.dumps(dict.fromkeys(orjson.loads(stored.read_bytes()), "wrong")))
    try:
        assert migration_parents("billing.Invoice", summary_cache(broken)) == expected
    finally:
        cache_file.chmod(0o600)
    assert capsys.readouterr().err.count("cannot use the cache") == (fault == "unreadable")
