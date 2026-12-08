"""Core edges of hand-written records, linked by the native engine."""

from __future__ import annotations

import pytest

from hoglint.constants import statement_flags
from hoglint.core.config import CoreConfig, ExportSurface
from hoglint.model import Context, Resolution
from hoglint.outputs.tach_map import TachMap

from core.support import FileFacts, build, edges_of

# The extractor's statement flags, from the built engine: a missing one fails collection here.
FUNC = statement_flags()["FUNC"]
TC_ELSE = statement_flags()["TC_ELSE"]
TRY = statement_flags()["TRY"]
TYPE_ONLY = statement_flags()["TYPE_ONLY"]

VIEWS = "web/views.py"


def repo() -> list[FileFacts]:
    return [
        FileFacts("checkout/__init__.py"),
        FileFacts("checkout/logic.py").define("charge").define("refund"),
        FileFacts("checkout/facade/__init__.py").import_from("api", "charge", level=1),
        FileFacts("checkout/facade/api.py").import_from("checkout.logic", "charge"),
        FileFacts("checkout/compat.py").import_from("django.db", "models"),
        FileFacts("checkout/lazy.py")
        .define("__getattr__")
        .assign("_BASE", {"s": "checkout."})
        .assign("_LAZY", {"dict": [[{"s": "refund"}, {"s": "logic"}]]}),
        FileFacts("checkout/lazygone.py")
        .define("__getattr__")
        .assign("_LAZY", {"dict": [[{"s": "ghost"}, {"s": "checkout.gone"}], [{"s": "label"}, {"s": "Run it"}]]}),
        FileFacts("nspkg/sub/mod.py"),
        FileFacts("checkout/optional.py")
        .import_from("checkout.logic", "refund", flags=TRY)
        .assign("refund", None, flags=TRY),
        FileFacts(VIEWS)
        .import_from("checkout.facade", "charge")
        .import_from("checkout.compat", "models")
        .import_from("checkout.lazy", "refund")
        .import_from("checkout.missing", "thing")
        .import_module("requests")
        .import_from("too_far", "x", level=3)
        .import_module("nspkg.sub")
        .import_from("checkout.optional", "refund")
        .ref("charge", chain="()", up="expr")
        .string("checkout.facade.api.charge", up="arg:0:mock.patch decorator")
        .string("checkout.logic.gone", up="expr")
        .string("checkout.team", up="kw:to:ForeignKey"),
    ]


@pytest.mark.parametrize(
    ("surface", "resolution", "origin", "via"),
    [
        ("checkout.facade.charge", Resolution.RESOLVED, "checkout.logic.charge", ["checkout.facade.api.charge"]),
        ("checkout.compat.models", Resolution.EXTERNAL, "django.db.models", []),
        ("checkout.lazy.refund", Resolution.RESOLVED, "checkout.logic.refund", []),
        ("checkout.missing.thing", Resolution.UNRESOLVED, None, []),
        ("requests", Resolution.EXTERNAL, "requests", []),
        ("...too_far.x", Resolution.UNRESOLVED, None, []),
        ("nspkg.sub", Resolution.RESOLVED, "nspkg.sub", []),
        ("checkout.optional.refund", Resolution.RESOLVED, "checkout.logic.refund", []),
    ],
)
def test_import_edges_keep_surface_via_and_origin(
    surface: str, resolution: Resolution, origin: str | None, via: list[str]
) -> None:
    edges = {edge.surface: edge for edge in edges_of(build(repo()), "import", VIEWS)}
    edge = edges[surface]
    assert edge.resolution == resolution
    assert [str(t) for t in edge.targets] == ([origin] if origin else [])
    assert [str(hop) for hop in edge.via] == via


def test_a_lazy_name_gets_an_import_edge_that_does_not_run_on_import() -> None:
    [edge] = edges_of(build(repo()), "import", "checkout/lazy.py")
    assert (edge.surface, [str(t) for t in edge.targets], edge.resolution) == (
        "checkout.logic.refund",
        ["checkout.logic.refund"],
        Resolution.RESOLVED,
    )
    assert (edge.site.scope, edge.site.line) == ("<module>", 3)
    assert edge.contexts == {Context.PROD, Context.FUNCTION_LOCAL}
    assert edge.attrs == (("binds", "refund"), ("module", "checkout.logic"), ("lazy", "1"))


def test_a_lazy_name_whose_module_does_not_exist_gets_an_unresolved_edge() -> None:
    [edge] = edges_of(build(repo()), "import", "checkout/lazygone.py")
    assert (edge.surface, edge.targets, edge.resolution) == ("checkout.gone.ghost", (), Resolution.UNRESOLVED)
    assert (edge.site.line, edge.contexts) == (2, {Context.PROD, Context.FUNCTION_LOCAL})
    assert edge.attrs == (("binds", "ghost"), ("lazy", "1"))


def test_a_relative_import_above_the_top_package_keeps_the_name_it_binds() -> None:
    edges = {edge.surface: edge for edge in edges_of(build(repo()), "import", VIEWS)}
    assert edges["...too_far.x"].attrs == (("binds", "x"),)


def test_reference_names_surface_and_origin_with_a_use_position() -> None:
    [edge] = edges_of(build(repo()), "reference", VIEWS)
    assert (edge.surface, str(edge.target), edge.use) == ("checkout.facade.charge", "checkout.logic.charge", "call")


@pytest.mark.parametrize(
    ("listed", "expected"),
    [
        ((), []),
        (
            ("checkout.logic.charge",),
            [
                ("checkout.facade.charge", "checkout.logic.charge", "other", ""),
                ("checkout.logic.charge", "checkout.logic.charge", "attribute", ".retry"),
            ],
        ),
    ],
)
def test_a_use_of_a_listed_name_is_a_reference_edge(
    listed: tuple[str, ...], expected: list[tuple[str, str, str, str]]
) -> None:
    files = [
        FileFacts("checkout/__init__.py"),
        FileFacts("checkout/logic.py").define("charge").define("refund"),
        FileFacts("checkout/facade.py").import_from("checkout.logic", "charge"),
        FileFacts(VIEWS)
        .import_from("checkout.facade", "charge")
        .import_module("checkout.logic", asname="logic")
        .use("charge")
        .use("logic", "charge.retry")
        .use("logic", "refund"),
    ]
    edges = edges_of(build(files, CoreConfig(reference_names=listed)), "reference", VIEWS)
    assert [(edge.surface, str(edge.target), edge.use, edge.attr("chain")) for edge in edges] == expected


def test_a_listed_name_read_through_a_module_alias_of_an_export_has_one_edge() -> None:
    files = [
        FileFacts("checkout/__init__.py"),
        FileFacts("checkout/logic.py").define("charge"),
        FileFacts(VIEWS).import_module("checkout.logic", asname="logic").use("logic", "charge"),
    ]
    config = CoreConfig(
        reference_names=("checkout.logic.charge",), export_surfaces=(ExportSurface("", ("checkout/**",)),)
    )
    edges = edges_of(build(files, config), "reference", VIEWS)
    assert [(edge.surface, str(edge.target)) for edge in edges] == [("checkout.logic.charge", "checkout.logic.charge")]


@pytest.mark.parametrize(
    ("surface", "expected"),
    [
        ("checkout.facade.api.charge", (Resolution.RESOLVED, "patch-target")),
        # A literal that resolves to nothing, outside a path position, is a label, not a path.
        ("checkout.logic.gone", None),
        ("checkout.team", None),
    ],
)
def test_dotted_path_strings(surface: str, expected: tuple[Resolution, str] | None) -> None:
    edges = {edge.surface: edge for edge in edges_of(build(repo()), "dotted-path", VIEWS)}
    found = edges.get(surface)
    read = (found.resolution, found.attr("role")) if found is not None else None
    assert read == expected


@pytest.mark.parametrize(
    ("path", "flags", "expected"),
    [
        ("web/a.py", 0, {Context.PROD}),
        ("web/a.py", TYPE_ONLY, {Context.PROD, Context.TYPE_ONLY}),
        ("web/a.py", TC_ELSE, {Context.PROD, Context.TYPE_CHECKING_ELSE}),
        ("web/a.py", FUNC, {Context.PROD, Context.FUNCTION_LOCAL}),
        ("web/a.py", TRY, {Context.PROD, Context.CONDITIONAL}),
        ("web/tests/test_a.py", 0, {Context.TEST}),
        ("web/a.pyi", 0, {Context.PROD, Context.TYPE_ONLY}),
    ],
)
def test_contexts_come_from_syntax_and_path(path: str, flags: int, expected: set[Context]) -> None:
    files = [
        FileFacts("checkout/logic.py").define("charge"),
        FileFacts(path).import_from("checkout.logic", "charge", flags=flags),
    ]
    [edge] = edges_of(build(files), "import", path)
    assert edge.contexts == expected


@pytest.mark.parametrize(
    ("chain", "up", "position"),
    [
        ("()", "expr", "call"),
        ("[]", "return", "subscript"),
        (".objects", "assign:x", "attribute"),
        ("", "arg:1:isinstance if-test", "argument"),
        ("", "await return", "return"),
        ("", "assign:x", "store"),
        ("", "param-ann:x", "annotation"),
        ("", "returns", "annotation"),
        ("", "base:0", "base"),
        ("", "for-iter", "iterate"),
        ("", "assign-target", "target"),
    ],
)
def test_use_positions_are_neutral(chain: str, up: str, position: str) -> None:
    files = [
        FileFacts("checkout/logic.py").define("charge"),
        FileFacts(VIEWS).import_from("checkout.logic", "charge").ref("charge", chain=chain, up=up),
    ]
    [edge] = edges_of(build(files), "reference", VIEWS)
    assert edge.use == position


@pytest.mark.parametrize("kind", ["reference", "dotted-path", "dynamic-import"])
def test_row_flags_give_refs_strs_and_calls_their_statement_context(kind: str) -> None:
    files = [
        FileFacts("checkout/logic.py").define("charge"),
        FileFacts(VIEWS)
        .import_from("checkout.logic", "charge")
        .import_module("importlib")
        .ref("charge", chain="()", flags=TYPE_ONLY)
        .string("checkout.logic.charge", up="arg:0:patch expr", flags=TYPE_ONLY)
        .call("importlib.import_module", [{"s": "checkout.logic"}], [], flags=TYPE_ONLY),
    ]
    [edge] = edges_of(build(files), kind, VIEWS)
    assert edge.contexts == {Context.PROD, Context.TYPE_ONLY}


@pytest.mark.parametrize("path_modules", [(), ("checkout.conf*",)])
def test_a_path_module_reads_every_string_that_names_a_module_as_a_path(path_modules: tuple[str, ...]) -> None:
    files = [
        FileFacts("checkout/logic.py").define("charge"),
        FileFacts("checkout/conf.py").string("checkout.logic.charge", up="elt:list assign:APPS"),
    ]
    edges = edges_of(build(files, CoreConfig(path_modules=path_modules)), "dotted-path", "checkout/conf.py")
    assert [edge.surface for edge in edges] == (["checkout.logic.charge"] if path_modules else [])


@pytest.mark.parametrize(
    ("args", "kws", "surface", "argument"),
    [
        ([{"s": "checkout.logic"}], [], "checkout.logic", "literal"),
        ([], [["name", {"s": "checkout.logic"}]], "checkout.logic", "literal"),
        ([], [["package", {"s": "checkout"}]], "", "missing"),
        ([], [[None, "options"]], "", "missing"),
    ],
)
def test_dynamic_import_reads_the_module_name_argument(args: list, kws: list, surface: str, argument: str) -> None:
    files = [
        FileFacts("checkout/logic.py"),
        FileFacts(VIEWS).import_module("importlib").call("importlib.import_module", args, kws),
    ]
    [edge] = edges_of(build(files), "dynamic-import", VIEWS)
    assert (edge.surface, edge.attr("argument")) == (surface, argument)


@pytest.mark.parametrize(
    ("facts", "counted"),
    [
        (FileFacts(VIEWS).import_from("checkout.logic", "charge", flags=TYPE_ONLY), False),
        (FileFacts(VIEWS).import_from("checkout.logic", "charge", flags=TC_ELSE), False),
        (FileFacts(VIEWS).import_from("checkout.logic", "charge", flags=TRY), True),
        (FileFacts(VIEWS).string("checkout.logic.charge", up="arg:0:patch expr", flags=TYPE_ONLY), True),
    ],
)
def test_tach_map_skips_imports_in_either_type_checking_branch(facts: FileFacts, counted: bool) -> None:
    files = [FileFacts("checkout/__init__.py"), FileFacts("checkout/logic.py").define("charge"), facts]
    graph = build(files)
    mapping = TachMap(graph, [f.record["path"] for f in files]).dependents()
    assert mapping == ({"checkout/logic.py": [VIEWS]} if counted else {})


def test_a_decorator_call_passing_frozen_true_marks_its_decorate_edge_frozen() -> None:
    frozen = {"call": "dataclass", "kw": [["frozen", True]]}
    plain = {"call": "dataclass", "kw": [["frozen", False]]}
    facts = (
        FileFacts("app/shapes.py").define("Point", kind="class", dec=[frozen]).define("Box", kind="class", dec=[plain])
    )
    edges = edges_of(build([facts]), "decorate", "app/shapes.py")
    assert [(edge.attr("decorated"), edge.attr("frozen")) for edge in edges] == [("Point", "1"), ("Box", "")]


def test_a_package_stub_wins_over_the_stub_of_the_module_it_shadows() -> None:
    """With `pkg.py`, `pkg.pyi`, `pkg/__init__.py` and `pkg/__init__.pyi`, the package is imported,
    so its own stub fills in names and the shadowed module's stub exposes none."""
    files = [
        FileFacts("pkg.py"),
        FileFacts("pkg.pyi").define("module_only"),
        FileFacts("pkg/__init__.py"),
        FileFacts("pkg/__init__.pyi").define("package_only"),
        FileFacts(VIEWS).import_from("pkg", "module_only").import_from("pkg", "package_only"),
    ]
    edges = {edge.surface: edge.resolution for edge in edges_of(build(files), "import", VIEWS)}
    assert edges["pkg.package_only"] == Resolution.RESOLVED
    assert edges["pkg.module_only"] != Resolution.RESOLVED
