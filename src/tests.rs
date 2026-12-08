//! One small Python snippet per fact kind, with the rows and `cfg` ids it must give.

use crate::{ExtractConfig, FileRecord, Kind, Kinds, Status, extract, record_line, sha256_hex};

fn strings(items: &[&str]) -> Vec<String> {
    items.iter().map(ToString::to_string).collect()
}

/// `--first-party app --watch-callees import_module,get_model --watch-prefixes register_
/// --watch-keys kind`.
fn config() -> ExtractConfig {
    ExtractConfig::new(strings(&["app"])).watching(
        strings(&["import_module", "get_model"]),
        strings(&["register_"]),
        strings(&["kind"]),
    )
}

fn record_with(raw: &[u8], config: &ExtractConfig) -> FileRecord {
    extract(raw, sha256_hex(raw), config)
}

fn record(raw: &[u8]) -> FileRecord {
    record_with(raw, &config())
}

fn line_with(source: &str, config: &ExtractConfig) -> serde_json::Value {
    let record = record_with(source.as_bytes(), config);
    let line = record_line(&record, &config.config_id(), "f.py").unwrap();
    serde_json::from_str(&line).unwrap()
}

/// The JSON of one fact list of the record for `source`, or "" when the list is empty.
fn facts(source: &str, kind: &str) -> String {
    let value = line_with(source, &config());
    value.get(kind).map(ToString::to_string).unwrap_or_default()
}

/// The fact list keys of a record line.
fn kinds_of(value: &serde_json::Value) -> Vec<String> {
    let envelope = ["bytes", "cfg", "path", "sha256", "status", "v"];
    let keys = value.as_object().unwrap().keys();
    keys.filter(|key| !envelope.contains(&key.as_str()))
        .cloned()
        .collect()
}

#[test]
fn imports_carry_flags_and_relative_levels() {
    let source = "\
import os.path
from app.models import Thing as T
from . import sibling
if TYPE_CHECKING:
    from app import Other
else:
    import json
";
    assert_eq!(
        facts(source, "imports"),
        r#"[[-1,1,7,0,"os.path",0,null,null],[-1,2,23,0,"app.models",0,"Thing","T"],[-1,3,14,0,null,1,"sibling",null],[-1,5,20,1,"app",0,"Other",null],[-1,7,11,2,"json",0,null,null]]"#
    );
}

#[test]
fn defs_encode_headers_and_none_annotations() {
    let source = r#"@register(1, name="x")
async def fetch(a: int, /, b=None, *rest, c: "app.Thing" = 2, **kw) -> None:
    """Doc."""
    ...

class Box(Base, metaclass=Meta):
    def size(self) -> int | None:
        return 1
"#;
    assert_eq!(
        facts(source, "defs"),
        r#"[{"c":0,"dec":[{"args":[1],"call":"register","kw":[["name",{"s":"x"}]]}],"e":4,"k":"async","l":2,"n":"fetch","params":[["a","po","int"],["b","a"],["rest","va"],["c","ko",{"s":"app.Thing","sa":"app.Thing"},2],["kw","kw"]],"ret":"None","s":-1,"stub":true},{"bases":["Base"],"c":0,"e":8,"k":"class","kw":[["metaclass","Meta"]],"l":6,"n":"Box","s":-1},{"c":4,"e":8,"f":8,"k":"def","l":7,"n":"size","params":[["self","a"]],"ret":{"bin":"|","l":"int","r":"None"},"s":1}]"#
    );
}

#[test]
fn methods_record_what_they_assign_to_their_first_parameter() {
    let source = r"class Menu:
    family: Family

    def __init__(self, kind):
        self.family = FAMILIES[kind]
        self.size: int = 3
        self.a, other = pair()
        if kind:
            self.count += 1

        def later():
            self.late = Late()

        def own(self):
            self.own = Own()

    @staticmethod
    def build(kind):
        kind.x = 1

def outside(self):
    self.free = 1
";
    let defs: Vec<String> = line_with(source, &config())["defs"]
        .as_array()
        .unwrap()
        .iter()
        .map(|d| format!("{} {}", d["n"], d["attrs"]))
        .collect();
    assert_eq!(
        defs,
        [
            r#""Menu" null"#,
            r#""__init__" [[5,"family",{"i":"kind","sub":"FAMILIES"}],[6,"size",3,"int"],[7,"a",{"o":"unspelled"}],[9,"count",{"o":"unspelled"}],[12,"late",{"o":"unspelled"}]]"#,
            r#""later" null"#,
            r#""own" null"#,
            r#""build" [[19,"x",1]]"#,
            r#""outside" null"#,
        ]
    );
}

#[test]
fn assigns_cover_module_and_class_scope_only() {
    let source = r#"LIMIT: int = 10
ITEMS = [a, b] + EXTRA
NOTHING = None
try:
    COUNT += 1
except ImportError:
    pass

class Config:
    name = "box"

def local():
    hidden = 1
"#;
    assert_eq!(
        facts(source, "assigns"),
        r#"[{"ann":"int","c":0,"l":1,"op":":","s":-1,"t":["LIMIT"],"v":10},{"c":0,"l":2,"op":"=","s":-1,"t":["ITEMS"],"v":{"bin":"+","l":{"list":["a","b"]},"r":"EXTRA"}},{"c":0,"l":3,"op":"=","s":-1,"t":["NOTHING"]},{"c":4,"f":16,"l":5,"op":"+=","s":-1,"t":["COUNT"],"v":1},{"c":4,"f":8,"l":10,"op":"=","s":0,"t":["name"],"v":{"s":"box"}}]"#
    );
}

#[test]
fn refs_and_derived_locals_carry_their_statement_flags() {
    let source = "\
from app.models import Thing
from app import models

def view():
    x = Thing.objects
    y = x.filter()
    return y.first(), models.Other, z

z = 1

if TYPE_CHECKING:
    Thing.check()
";
    assert_eq!(
        facts(source, "refs"),
        r#"[[0,-1,5,8,4,"Thing",".objects","assign:x"],[0,-1,7,22,4,"models",".Other","elt:tuple return"],[-1,-1,12,4,1,"Thing",".check()","expr"]]"#
    );
    assert_eq!(
        facts(source, "derived"),
        r#"[[0,-1,6,8,4,"x",".filter()","assign:y",0],[0,-1,7,11,4,"y",".first()","elt:tuple return",0]]"#
    );
}

#[test]
fn derived_locals_ignore_source_order() {
    let source = "\
from app.models import Thing

def view():
    def inner():
        return later.go()
    later = first.all()
    first = Thing.objects
";
    assert_eq!(
        facts(source, "derived"),
        r#"[[1,-1,5,15,4,"later",".go()","return",0],[0,-1,6,12,4,"first",".all()","assign:later",0]]"#
    );
}

#[test]
fn a_local_assignment_shadows_an_import_of_another_function() {
    let source = "\
from app.models import Thing

def sweep():
    BATCH_SIZE = 500
    return Thing.objects.all()[:BATCH_SIZE]

def refresh():
    from app.constants import BATCH_SIZE
    return BATCH_SIZE
";
    assert_eq!(
        facts(source, "refs"),
        r#"[[0,-1,5,11,4,"Thing",".objects.all()[]","return"],[1,-1,9,11,4,"BATCH_SIZE","","return"]]"#
    );
}

#[test]
fn a_parameter_shadows_an_imported_name() {
    let source = "\
from app import config

def run(config):
    return config.load()

def other():
    return config.load()
";
    assert_eq!(facts(source, "uses"), r#"[[1,-1,"config",".load",1,7,11]]"#);
}

#[test]
fn a_function_local_import_binds_in_its_function_and_its_closures() {
    let source = "\
def pick(flag):
    if flag:
        from app.one import Config as config
    else:
        from app.two import Config as config

    def inner():
        return config.load()

    return config.load(), inner
";
    assert_eq!(
        facts(source, "refs"),
        r#"[[1,-1,8,15,4,"config",".load()","return"],[0,-1,10,11,4,"config",".load()","elt:tuple return"]]"#
    );
}

#[test]
fn a_module_import_reaches_functions_that_do_not_bind_the_name() {
    let source = "\
from app.models import Thing

def read():
    return Thing

def reset():
    global Thing
    Thing = None
    return Thing

class Box:
    kind = Thing
    Thing = 1

    def size(self):
        return Thing
";
    assert_eq!(
        facts(source, "refs"),
        r#"[[0,-1,4,11,4,"Thing","","return"],[1,-1,8,4,4,"Thing","","assign-target"],[1,-1,9,11,4,"Thing","","return"],[2,-1,12,11,8,"Thing","","assign:kind"],[2,-1,13,4,8,"Thing","","assign-target"],[3,-1,16,15,12,"Thing","","return"]]"#
    );
}

#[test]
fn an_import_under_global_binds_the_module_name() {
    let source = "\
def load():
    global Thing
    from app.models import Thing

def read():
    return Thing
";
    assert_eq!(
        facts(source, "refs"),
        r#"[[1,-1,6,11,4,"Thing","","return"]]"#
    );
}

#[test]
fn a_class_body_reads_the_module_import_before_it_binds_the_name() {
    let source = "\
from app.models import Thing

def f(Thing):
    class C:
        seen = Thing
        Thing = 1
    return C.seen
";
    assert_eq!(
        facts(source, "refs"),
        r#"[[1,-1,5,15,12,"Thing","","assign:seen"],[1,-1,6,8,12,"Thing","","assign-target"]]"#
    );
}

#[test]
fn a_lambda_and_a_comprehension_in_a_class_skip_its_global() {
    let source = "\
def f():
    from app.models import Thing

    class C:
        global Thing
        get = lambda: Thing
        items = [Thing for _ in (0,)]

    return C
";
    assert_eq!(
        facts(source, "refs"),
        r#"[[1,-1,6,22,12,"Thing","","lambda assign:get"],[1,-1,7,17,12,"Thing","","comp:elt assign:items"]]"#
    );
}

#[test]
fn a_module_star_import_may_bind_the_name() {
    let source = "\
from app.models import *

def load():
    from app.models import Thing
    return Thing

Thing.objects.all()
";
    assert_eq!(
        facts(source, "refs"),
        r#"[[0,-1,5,11,4,"Thing","","return"],[-1,-1,7,0,0,"Thing",".objects.all()","expr"]]"#
    );
}

#[test]
fn a_private_name_is_mangled_by_the_class_around_it() {
    let source = "\
from app.models import Thing as __Thing

class C:
    def f(self, __Thing):
        class _:
            def g(self):
                return __Thing
        return _
";
    assert_eq!(
        facts(source, "refs"),
        r#"[[3,-1,7,23,12,"__Thing","","return"]]"#
    );
}

#[test]
fn a_global_of_a_private_name_declares_its_mangled_spelling() {
    let source = "\
from app.models import Thing as _C__A

class C:
    def f(self, _C__A):
        def read():
            global __A
            return _C__A
        return read()
";
    assert_eq!(
        facts(source, "refs"),
        r#"[[2,-1,7,19,12,"_C__A","","return"]]"#
    );
}

#[test]
fn an_import_of_a_private_name_binds_its_mangled_spelling() {
    let source = "\
from app.models import Thing as _C__A

class C:
    def f(self, _C__A):
        from app.models import Other as __A
        return _C__A
";
    assert_eq!(
        facts(source, "refs"),
        r#"[[1,-1,6,15,12,"_C__A","","return"],[1,-1,6,15,12,"__A","","return"]]"#
    );
}

#[test]
fn a_mangled_read_finds_a_local_import_of_the_private_name() {
    let source = "\
class C:
    def f(self):
        from app.models import Thing as __A
        return _C__A
";
    assert_eq!(
        facts(source, "refs"),
        r#"[[1,-1,4,15,12,"__A","","return"]]"#
    );
}

#[test]
fn a_private_read_finds_a_local_import_of_the_mangled_name() {
    let source = "\
class C:
    def f(self):
        from app.models import Thing as _C__A
        return __A
";
    assert_eq!(
        facts(source, "refs"),
        r#"[[1,-1,4,15,12,"_C__A","","return"]]"#
    );
}

#[test]
fn calls_keep_watched_callees_with_shallow_arguments() {
    let source = r#"import importlib

def load():
    try:
        importlib.import_module("app.plugins", package=None)
    except ImportError:
        pass
    apps.get_model("app", "Thing")
    receiver([post_save, post_delete], sender=Thing)
    register_hook((a.b, c), [1, x])
"#;
    assert_eq!(
        facts(source, "calls"),
        r#"[[0,-1,5,8,20,"importlib.import_module",[{"s":"app.plugins"}],[["package",null]]],[0,-1,8,4,4,"apps.get_model",[{"s":"app"},{"s":"Thing"}],[]],[0,-1,10,4,4,"register_hook",[{"tuple":["a.b","c"]},{"o":"List"}],[]]]"#
    );
    let unwatched = ExtractConfig::new(strings(&["app"]));
    assert!(line_with(source, &unwatched).get("calls").is_none());
}

#[test]
fn a_hook_call_keeps_its_arguments_through_an_import_alias_and_a_call_argument_keeps_its_callee() {
    let source = r#"from app.hooks import add_hook as on_ready, add_hook
from app.other import add_hook as unrelated

def wire():
    on_ready(handler)
    add_hook(Provider(), key="x")
    unrelated(other)
    apps.get_model(Thing())
"#;
    let hooks = config().watching_hooks(strings(&["add_hook"]));
    assert_eq!(
        line_with(source, &hooks)["calls"].to_string(),
        r#"[[0,-1,5,4,4,"on_ready",["handler"],[]],[0,-1,6,4,4,"add_hook",[{"call":"Provider","o":"Call"}],[["key",{"s":"x"}]]],[0,-1,7,4,4,"unrelated",["other"],[]],[0,-1,8,4,4,"apps.get_model",[{"o":"Call"}],[]]]"#
    );
    // Without the hook watch, neither alias is a watched callee.
    assert_eq!(
        line_with(source, &config())["calls"]
            .as_array()
            .map(Vec::len),
        Some(1)
    );
    // The option is part of the record's cfg only when it is set.
    assert_ne!(hooks.config_id(), config().config_id());
}

#[test]
fn a_mention_name_away_from_a_callee_gets_a_mentions_row() {
    let source = r#"app.discover()
Celery("x").discover(force=True)
run = app.discover
partial(app.discover, force=True)()
getattr(app, "discover")()
app.discover = None
getattr(app, f"discover")()
getattr(app, f"dis" "cover")()
getattr(app, f"{prefix}cover")()

def later():
    return discover
"#;
    let mentions = config().watching_mentions(strings(&["discover"]));
    // An f-string with no fields is a constant; one with a field is built at run time.
    assert_eq!(
        line_with(source, &mentions)["mentions"].to_string(),
        r#"[[-1,-1,3,6,0,"discover"],[-1,-1,4,8,0,"discover"],[-1,-1,5,13,0,"discover"],[-1,-1,6,0,0,"discover"],[-1,-1,7,13,0,"discover"],[-1,-1,8,13,0,"discover"],[0,-1,12,11,4,"discover"]]"#
    );
    // Without the watch, the record has no mentions and keeps its `cfg`.
    assert!(line_with(source, &config()).get("mentions").is_none());
    assert_ne!(mentions.config_id(), config().config_id());
}

#[test]
fn a_loop_over_a_literal_sequence_gives_one_call_row_per_value() {
    let source = r#"LABELS = ("app.Thing", "app.Other")
GROWN = ["app.Thing"]
GROWN.append("app.More")
TWICE = ("app.Thing",)
TWICE = ("app.Other",)

def wire():
    local = ["app.Local"]
    for label in LABELS:
        apps.get_model(label)
        register_later(lambda: apps.get_model(label))
    for label in local:
        apps.get_model(label)
    for label in ("app.Inline",):
        for kind in (a.b, c):
            register_kind(label, kind=kind)
    for label in GROWN:
        apps.get_model(label)
    for label in TWICE:
        apps.get_model(label)
    for label in LABELS:
        label = label.lower()
        apps.get_model(label)
"#;
    assert_eq!(
        facts(source, "calls"),
        r#"[[0,-1,10,8,68,"apps.get_model",[{"s":"app.Other"}],[]],[0,-1,10,8,68,"apps.get_model",[{"s":"app.Thing"}],[]],[0,-1,11,8,68,"register_later",[{"o":"Lambda"}],[]],[0,-1,11,31,68,"apps.get_model",["label"],[]],[0,-1,13,8,68,"apps.get_model",[{"s":"app.Local"}],[]],[0,-1,16,12,68,"register_kind",[{"s":"app.Inline"}],[["kind","a.b"]]],[0,-1,16,12,68,"register_kind",[{"s":"app.Inline"}],[["kind","c"]]],[0,-1,18,8,68,"apps.get_model",["label"],[]],[0,-1,20,8,68,"apps.get_model",["label"],[]],[0,-1,23,8,68,"apps.get_model",["label"],[]]]"#
    );
}

#[test]
fn strs_tags_and_names_read_string_literals() {
    let source = r#"PATH = "app.models.Thing"
PARTS = ("app.views." "Home")
LABEL = "Thing"
NOTE = "see <Widget> and <Box"
if TYPE_CHECKING:
    TARGET = "app.typing.Alias"
"#;
    assert_eq!(
        facts(source, "strs"),
        r#"[[-1,-1,1,7,0,"app.models.Thing","","assign:PATH"],[-1,-1,2,9,0,"app.views.Home","","assign:PARTS",[null,"Home"]],[-1,-1,6,13,1,"app.typing.Alias","","assign:TARGET"]]"#
    );
    assert_eq!(
        facts(source, "tags"),
        r#"[[-1,-1,4,7,0,"Box"],[-1,-1,4,7,0,"Widget"]]"#
    );
    assert_eq!(facts(source, "names"), r#"[[-1,-1,"Thing",1,3,8]]"#);
}

#[test]
fn uses_and_callees_count_per_scope() {
    let source = r#"import os
from django import forms

def f():
    os.path.join("a", "b")
    os.getcwd()
    forms.Form()
    return "Widget", "Widget"
"#;
    assert_eq!(
        facts(source, "uses"),
        r#"[[0,-1,"os",".path.join",1,5,4],[0,-1,"os",".getcwd",1,6,4],[0,-1,"forms",".Form",1,7,4]]"#
    );
    assert_eq!(
        facts(source, "callees"),
        r#"[[0,-1,"os.path.join",1,5,4],[0,-1,"os.getcwd",1,6,4],[0,-1,"forms.Form",1,7,4]]"#
    );
    assert_eq!(facts(source, "names"), r#"[[0,-1,"Widget",2,8,11]]"#);
}

#[test]
fn listed_names_are_the_imports_used_only_inside_literals() {
    let source = r#"from app.temporal import WORKFLOWS, create_schedule, run_job, load_all
from app import plugins

schedules = [create_schedule, run_job]
specs = [("queue", OTHER + WORKFLOWS, [*load_all])]
run_job()
plugins.register()
"#;
    assert_eq!(
        facts(source, "listed"),
        r#"[[-1,-1,"create_schedule",1,4,13],[-1,-1,"WORKFLOWS",1,5,27],[-1,-1,"load_all",1,5,40]]"#
    );
}

#[test]
fn watched_keys_and_branches() {
    let source = r#"QUERY = {"kind": "TrendsQuery", "series": []}
if mode == "fast":
    run({"kind": Kind.FAST})
"#;
    assert_eq!(
        facts(source, "watched"),
        r#"[[-1,-1,1,17,0,"kind",{"s":"TrendsQuery"},"","assign:QUERY"],[-1,-1,3,17,32,"kind","Kind.FAST","","arg:0:run expr"]]"#
    );
    assert_eq!(
        facts(source, "branches"),
        r#"[[-1,-1,2,0,0,3,{"cmp":"mode","cs":[{"s":"fast"}],"ops":["=="]}]]"#
    );
    let unwatched = ExtractConfig::new(strings(&["app"]));
    assert!(line_with(source, &unwatched).get("watched").is_none());
}

#[test]
fn records_carry_only_the_requested_kinds_and_name_them_in_cfg() {
    let source = r#"import importlib
from app.models import Thing

def load():
    try:
        importlib.import_module("app.plugins", package=None)
    except ImportError:
        pass
    x = Thing.objects
    return x.first()
"#;
    let full = line_with(source, &config());
    // Every kind, `mentions` included, names this `cfg`.
    assert_eq!(full["cfg"], "4482c9fa");
    assert_eq!(
        kinds_of(&full),
        // `escapes`: `x = Thing.objects` binds a value that may be a module (`!` rows, round 9).
        strings(&[
            "binds", "callees", "calls", "defs", "derived", "escapes", "imports", "refs", "strs",
            "uses"
        ])
    );
    let cases: [(&[Kind], &str, &[&str]); 2] = [
        (
            &[Kind::Imports, Kind::Strs],
            "e7f751b1",
            &["imports", "strs"],
        ),
        (&[Kind::Derived], "e61ee8e4", &["derived"]),
    ];
    for (kinds, cfg, expected) in cases {
        let selected = ExtractConfig::new(strings(&["app"])).with_kinds(Kinds::of(kinds));
        let line = line_with(source, &selected);
        assert_eq!(line["cfg"], cfg);
        assert_eq!(kinds_of(&line), strings(expected));
        for kind in expected {
            assert_eq!(line[*kind], full[*kind]);
        }
    }
}

#[test]
fn lite_kinds_get_their_own_cfg() {
    let lite = config().with_kinds(Kinds::of(&[Kind::Imports, Kind::Defs, Kind::Assigns]));
    assert_eq!(lite.config_id(), "fc74c9c7");
    assert_ne!(lite.cache_namespace(), config().cache_namespace());
}

#[test]
fn files_cpython_rejects_get_a_status_words_and_no_facts() {
    let cases: [(&[u8], Status, &str); 3] = [
        (
            b"import os\ndef broken(:\n    pass\n",
            Status::SyntaxError,
            "line 2, column 12: Expected a parameter or the end of the parameter list",
        ),
        (
            b"x = 1\nNAME = \"\xff\"\n",
            Status::DecodeError,
            "line 2: byte 0xff is not UTF-8",
        ),
        (b"x = 1\0\n", Status::SyntaxError, "line 1: a null byte"),
    ];
    for (raw, status, error) in cases {
        let record = record(raw);
        assert_eq!((record.status, record.error.as_str()), (status, error));
        assert!(record.facts.imports.is_empty() && record.facts.assigns.is_empty());
        let line = record_line(&record, "cfg", "f.py").unwrap();
        assert!(line.contains(&format!(
            "\"error\":{}",
            serde_json::to_string(error).unwrap()
        )));
    }
    let line = record_line(&record(b"x = 1\n"), "cfg", "f.py").unwrap();
    assert!(!line.contains("\"error\""));
}

/// Each case as `CPython` 3.12 `ast.parse` reads it: a PEP 263 cookie on the first line, or on the
/// second after a line with no code, names the encoding; columns are UTF-8 byte offsets (the
/// `os` alias's `col_offset`: `é` takes two bytes, `€` three).
#[test]
fn a_coding_cookie_names_the_encoding_as_cpython_reads_it() {
    let ok: [(&[u8], (i64, i64)); 8] = [
        (
            b"# -*- coding: latin-1 -*-\nN = '\xe9'; import os\n",
            (2, 17),
        ),
        (
            b"# vim: set fileencoding=ISO-8859-1 :\nN = '\xe9'; import os\n",
            (2, 17),
        ),
        (
            b"#!/usr/bin/env python\n# coding=latin1\nN = '\xe9'; import os\n",
            (3, 17),
        ),
        (b"# coding: windows-1252\nN = '\x80'; import os\n", (2, 18)),
        (
            b"\xef\xbb\xbf# coding: utf-8-unix\nN = '\xc3\xa9'; import os\n",
            (2, 17),
        ),
        // A lone `\r` ends a line, so the cookie on the second line counts, and text after the
        // first line is not a cookie on it.
        (b"# a\r# coding: latin-1\rN = '\xe9'; import os\r", (3, 17)),
        (
            b"# header\rVALUE = 'coding: ascii'\rN = '\xc3\xa9'; import os\r",
            (3, 17),
        ),
        (b"# header\rimport os\r# coding: klingon\r", (2, 7)),
    ];
    for (raw, place) in ok {
        let record = record(raw);
        assert_eq!((record.status, record.error.as_str()), (Status::Ok, ""));
        let import = &record.facts.imports[0];
        assert_eq!((import.l, import.c), place);
    }
    let rejected: [(&[u8], &str); 8] = [
        (
            b"x = 1\n# coding: latin-1\nN = '\xe9'\n",
            "line 3: byte 0xe9 is not UTF-8",
        ),
        (
            b"x = 1  # coding: latin-1\nN = '\xe9'\n",
            "line 2: byte 0xe9 is not UTF-8",
        ),
        (
            b"# coding: utf-8\nN = '\xe9'\n",
            "line 2: byte 0xe9 is not UTF-8",
        ),
        (
            b"# coding: cp1252\nN = '\x81'\n",
            "line 2: byte 0x81 is not cp1252",
        ),
        (
            b"# coding: ascii\nN = '\xe9'\n",
            "line 2: byte 0xe9 is not ASCII",
        ),
        (
            b"# a\r\n# coding: ascii\rN = 1\r\nN = '\xe9'\n",
            "line 4: byte 0xe9 is not ASCII",
        ),
        (
            b"# coding: klingon\nN = 1\n",
            "the coding cookie names klingon, an encoding hoglint does not decode",
        ),
        (
            b"\xef\xbb\xbf# coding: latin-1\nN = 1\n",
            "the coding cookie names latin-1, and the file starts with a UTF-8 BOM",
        ),
    ];
    for (raw, error) in rejected {
        let record = record(raw);
        assert_eq!(
            (record.status, record.error.as_str()),
            (Status::DecodeError, error)
        );
    }
}

/// PEP 810: a lazy import runs the module at the name's first use, so it is the same import row as
/// an eager one (`x=1; ` takes the five columns `lazy ` does).
#[test]
fn a_lazy_import_is_an_import() {
    let lazy = "lazy import app.models\nlazy from app.views import page as p\nlazy import a, b.c\n";
    let eager =
        "x=1; import app.models\nx=1; from app.views import page as p\nx=1; import a, b.c\n";
    let record = record(lazy.as_bytes());
    assert_eq!((record.status, record.error.as_str()), (Status::Ok, ""));
    assert_eq!(facts(lazy, "imports"), facts(eager, "imports"));
    assert_eq!(record.facts.imports.len(), 4);
    // `lazy` stays a soft keyword: a name of that spelling is a name.
    assert_eq!(
        record_with(b"lazy = 1\nlazy.x = 2\n", &config()).status,
        Status::Ok
    );
}

#[test]
fn binds_counts_every_binding_of_a_module_level_name_and_no_other_scope() {
    let source = r#"from app.base import *
HANDLER = "a.b"
for HANDLER in []:
    pass

class Config:
    OTHER = 1

def rebind():
    global HANDLER
    HANDLER = "c.d"
    local = 1

ITEMS = [name for name in []]
"#;
    assert_eq!(
        facts(source, "binds"),
        r#"[[-1,-1,"HANDLER",3,2,0],[-1,-1,"Config",1,6,0],[-1,-1,"rebind",1,9,0],[-1,-1,"ITEMS",1,14,0]]"#
    );
}

/// `levels` lines of `head`, each indented one more than the last, then `pass`.
fn indented(head: &str, levels: usize) -> String {
    let mut text = String::new();
    for i in 0..levels {
        text += &" ".repeat(i);
        text += head;
        text += "\n";
    }
    text + &" ".repeat(levels) + "pass\n"
}

/// A file of one nesting shape, `levels` deep.
fn nested(shape: &str, levels: usize) -> String {
    match shape {
        "attribute" => format!("x = app{}\n", ".b".repeat(levels)),
        "plus" => format!("x = {}\n", vec!["a"; levels + 1].join(" + ")),
        "power" => format!("x = {}\n", vec!["a"; levels + 1].join(" ** ")),
        "not" => format!("x = {}a\n", "not ".repeat(levels)),
        "minus" => format!("x = {}a\n", "-".repeat(levels)),
        "list" => format!("x = {}a{}\n", "[".repeat(levels), "]".repeat(levels)),
        "call" => format!("x = {}a{}\n", "f(".repeat(levels), ")".repeat(levels)),
        "calls" => format!("x = a{}\n", "()".repeat(levels)),
        "subscript" => format!("x = a{}\n", "[0]".repeat(levels)),
        "lambda" => format!("x = {}a\n", "lambda: ".repeat(levels)),
        "ternary" => format!("x = {}a\n", "a if b else ".repeat(levels)),
        "if" => indented("if a:", levels),
        "def" => indented("def f():", levels),
        _ => unreachable!("no shape {shape}"),
    }
}

const SHAPES: [&str; 13] = [
    "attribute",
    "plus",
    "power",
    "not",
    "minus",
    "list",
    "call",
    "calls",
    "subscript",
    "lambda",
    "ternary",
    "if",
    "def",
];

/// Finding 6c of the Dec 8 review: 20,000 `.b` steps overflowed the stack and killed the run with
/// a signal. Per shape, the deepest file the cap lets through is extracted on a 2 MB stack (a
/// worker thread's), and a file far deeper is `too_deep`, an unreadable file, not a crash.
#[test]
fn a_file_too_deep_to_walk_is_unreadable_and_the_deepest_walked_one_fits_a_worker_stack() {
    for shape in SHAPES {
        let (mut walked, mut deep) = (1, 4 * crate::source::MAX_DEPTH as usize);
        assert_eq!(
            record(nested(shape, walked).as_bytes()).status,
            Status::Ok,
            "{shape}"
        );
        while deep - walked > 1 {
            let middle = usize::midpoint(walked, deep);
            match record(nested(shape, middle).as_bytes()).status {
                Status::Ok => walked = middle,
                _ => deep = middle,
            }
        }
        let source = nested(shape, walked);
        let small = std::thread::Builder::new().stack_size(2 << 20);
        let status = small
            .spawn(move || record(source.as_bytes()).status)
            .unwrap()
            .join()
            .unwrap();
        assert_eq!(status, Status::Ok, "{shape} at {walked} levels");
        // An indented shape grows as the square of its depth, so it stops at four times the cap.
        let deeper = if matches!(shape, "if" | "def") {
            4 * walked
        } else {
            100_000
        };
        let source = nested(shape, deeper);
        let small = std::thread::Builder::new().stack_size(2 << 20);
        let record = small
            .spawn(move || record(source.as_bytes()))
            .unwrap()
            .join()
            .unwrap();
        let error = format!("nests deeper than {} levels", crate::source::MAX_DEPTH);
        assert_eq!(record.status, Status::TooDeep, "{shape}: {}", record.error);
        assert!(record.error.ends_with(&error), "{shape}: {}", record.error);
    }
    // A string annotation is parsed apart: one too deep reads as an annotation that does not
    // parse, and the file stays readable.
    let source = format!("x: \"{}a\" = 1\n", "-".repeat(100_000));
    let small = std::thread::Builder::new().stack_size(2 << 20);
    let status = small.spawn(move || record(source.as_bytes()).status);
    assert_eq!(status.unwrap().join().unwrap(), Status::Ok);
}

/// A conditional's kind reads each branch once: reading the other branch again for each one
/// doubled the work per nested conditional, so 22 levels took 1.8 s and 30 took minutes.
#[test]
fn a_nested_conditional_is_read_in_linear_time() {
    let source = format!("x = {}a\n", "a if b else ".repeat(60));
    let started = std::time::Instant::now();
    assert_eq!(record(source.as_bytes()).status, Status::Ok);
    assert!(started.elapsed().as_secs() < 10, "{:?}", started.elapsed());
}
