//! One traversal of a parsed module that collects every row list of an L1 record.

use crate::config::{ExtractConfig, Kind};
use crate::defs::{Bound, DefNode, DefTable, Patched, patched_names};
use crate::facts::flags::{BLOCK, CLASS, FUNC, IF, TC_ELSE, TRY, TYPE_ONLY};
use crate::facts::{
    Assign, Branch, Computed, DottedStr, Import, Ref, Site, Tag, TextKey, UseKey, WatchedCall,
    WatchedKey,
};
use crate::lookups::lookup_read;
use crate::loops::{Sequences, literal_elements, rebinds};
use crate::members::member_shape;
use crate::path::{Frame, climb, computed_read, getattr_literal, listed};
use crate::source::LineIndex;
use crate::strings::{is_dotted_path, is_identifier, is_symbolic, leading_attrs, tag_names};
use crate::value::{
    CallRead, Encoder, Keyword, MAX_NODES, Piece, StrValue, Value, binop, boolop, callee_text,
    chain_text, cmpop, keyword_name, unaryop,
};
use ruff_python_ast::visitor::{self, Visitor};
use ruff_python_ast::{self as ast, Expr, ExprContext, InterpolatedStringElement, Pattern, Stmt};
use ruff_text_size::{Ranged, TextSize};
use std::cell::RefCell;
use std::collections::{HashMap, HashSet};

/// Kinds whose rows come from expressions. Without any of them the walk skips expressions.
const EXPRESSION_KINDS: [Kind; 12] = [
    Kind::Callees,
    Kind::Calls,
    Kind::Computed,
    Kind::Derived,
    Kind::Escapes,
    Kind::Listed,
    Kind::Names,
    Kind::Refs,
    Kind::Strs,
    Kind::Tags,
    Kind::Uses,
    Kind::Watched,
];

/// Occurrence count and first position per aggregate key.
pub(crate) type Counts<K> = HashMap<K, (i64, i64, i64)>;

fn count<K: std::hash::Hash + Eq>(table: &mut Counts<K>, key: K, l: i64, c: i64) {
    let entry = table.entry(key).or_insert((0, l, c));
    entry.0 += 1;
    if (l, c) < (entry.1, entry.2) {
        entry.1 = l;
        entry.2 = c;
    }
}

fn is_type_checking_test(test: &Expr) -> bool {
    match test {
        Expr::Name(n) => n.id.as_str() == "TYPE_CHECKING",
        Expr::Attribute(a) => a.attr.as_str() == "TYPE_CHECKING",
        _ => false,
    }
}

/// `__name__ == "__main__"`, in either order.
fn is_main_test(test: &Expr) -> bool {
    let Expr::Compare(compare) = test else {
        return false;
    };
    let ([ast::CmpOp::Eq], [left, right]) = (&*compare.ops, &*compare.operands) else {
        return false;
    };
    let name = |expr: &Expr| matches!(expr, Expr::Name(n) if n.id.as_str() == "__name__");
    let main =
        |expr: &Expr| matches!(expr, Expr::StringLiteral(s) if s.value.to_str() == "__main__");
    (name(left) && main(right)) || (main(left) && name(right))
}

fn name_id(expr: &Expr) -> &str {
    match expr {
        Expr::Name(n) => n.id.as_str(),
        _ => "?",
    }
}

/// The methods that change a list, set or dict in place, read at module level as rows that add
/// to a name's items (`emit_mutation`).
const MUTATORS: [&str; 5] = ["append", "extend", "insert", "update", "add"];

/// What an expression is to the use reading (`Walker::kind_of`, the one function that gives
/// every expression its kind, at binding sites and at use sites alike). It keeps the receiver's
/// exact type and the set of source lists apart.
#[derive(Clone, Debug, PartialEq)]
struct Shape {
    /// Proved builtin-typed: a display, a literal, a comprehension, or a slice, copy, view or
    /// re-list of a value that is itself proved builtin-typed. Only then are its dunders builtin.
    exact: bool,
    /// It may be an item of its sources (never exact); else it is them, or holds their items.
    item: bool,
    /// A record (T3, T4): it holds what it was built with.
    record: bool,
    /// What of the value an expression is that only its parent keeps (`Part`).
    part: Part,
    /// Every name whose value it may be, or whose items it may hold or be: a name of a scope, or
    /// a class attribute by its dotted path (scope -1). A name's own sources are in it, so an
    /// escape lands on every root source.
    sources: Vec<(String, i64)>,
    /// The class attributes (dotted paths) whose body binding its exact type takes: a use that
    /// relies on that type writes them (`#Class.ATTR` in `name?...`), and the link makes the read
    /// an escape unless the class is stable.
    relies: Vec<String>,
}

/// A piece of a value that only one parent keeps (`Walker::step`).
#[derive(Clone, Copy, Debug, PartialEq)]
enum Part {
    /// The value, or the item, itself.
    Whole,
    /// A method of it that copies (`copy`, `keys`, `values`, `items`): only its call keeps it.
    Copier,
    /// A method of it that gives an item (`get`, `pop`): only its call keeps it.
    Picker,
    /// `*X`: only a list, tuple or set display keeps it.
    Star,
}

impl Shape {
    /// A value of none of the names: builtin-typed or not.
    fn fresh(exact: bool) -> Shape {
        Shape {
            exact,
            item: false,
            record: false,
            part: Part::Whole,
            sources: Vec::new(),
            relies: Vec::new(),
        }
    }

    /// A new container of these sources' items, builtin-typed or not.
    fn holding(exact: bool, sources: &[(String, i64)]) -> Shape {
        Shape {
            sources: sources.to_vec(),
            ..Shape::fresh(exact)
        }
    }

    /// A builtin-typed copy of a builtin-typed value's items, whose type relies on what the
    /// value's does.
    fn copy_of(kind: &Shape) -> Shape {
        Shape {
            relies: kind.relies.clone(),
            ..Shape::holding(true, &kind.sources)
        }
    }

    /// An item of these sources.
    fn item_of(sources: &[(String, i64)]) -> Shape {
        Shape {
            item: true,
            sources: sources.to_vec(),
            ..Shape::fresh(false)
        }
    }

    /// The least safe of both: builtin only when both are, every source of either.
    fn join(&self, other: &Shape) -> Shape {
        let mut sources = self.sources.clone();
        for source in &other.sources {
            if !sources.contains(source) {
                sources.push(source.clone());
            }
        }
        let part = if self.part == other.part {
            self.part
        } else {
            Part::Whole
        };
        let mut relies = self.relies.clone();
        for class in &other.relies {
            if !relies.contains(class) {
                relies.push(class.clone());
            }
        }
        Shape {
            exact: self.exact && other.exact,
            item: self.item || other.item,
            record: self.record || other.record,
            part,
            sources,
            relies,
        }
    }

    /// What a name bound to it holds: a part no parent kept is read as an item of its sources,
    /// whose uses escape for them.
    fn bound(self) -> Shape {
        if self.part == Part::Whole {
            return self;
        }
        Shape::item_of(&self.sources)
    }
}

/// One binding of an identity, as the inventory reads it (`Walker::survey`); `Walker::settle`
/// gives each its shape by `kind_of`.
enum Bind<'a> {
    /// `name = value` or `name: T = value`, in a scope.
    Value(&'a Expr, i64),
    /// A `for` target over this iterable, in a scope: an item of it.
    Items(&'a Expr, i64),
    /// `name += value` or `name |= value`, in a scope: a display or a literal keeps the name as
    /// it is; any other value adds its sources.
    Augment(&'a Expr, i64),
    /// Anything else.
    Opaque,
}

/// A module-level or class-body binding identity: (scope, name).
type Identity<'a> = (i64, &'a str);

/// What a name a store goes through stands for (`Walker::alias_target`).
enum Aliased<'a> {
    /// No name assigns it a name: itself.
    No,
    /// The name its chain of plain assignments reaches.
    To(&'a str),
    /// A chain that does not reach exactly one name: any module.
    Unknown,
}

/// A module value (round 9b, `Walker::follow`): the module a literal names (`.` the file's own;
/// None any), and what of it the value is.
#[derive(Clone, Debug, PartialEq)]
struct Tracked {
    module: Option<String>,
    member: Member,
}

/// What of a module a value is (`Tracked`).
#[derive(Clone, Debug, PartialEq)]
enum Member {
    /// The module itself.
    Module,
    /// Its namespace dict (`f.__globals__`, `m.__dict__`, `vars(m)`).
    Namespace,
    /// The member a literal names.
    Name(String),
    /// A member no literal names.
    Unknown,
}

/// Where a module value goes (`Walker::module_use`).
enum ModuleUse<'a> {
    Read,
    Alias(Vec<&'a str>),
    Changed(Member),
    Handed,
}

/// The objects the import system rule protects (round 11): what a value may be is keyed on the
/// object, whatever the spelling that reaches it (`Walker::protected`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Object {
    /// The module `sys`.
    Sys,
    /// The module `builtins`.
    Builtins,
    /// Shared import machinery (t30's ruling A): a module or a member of `importlib` (but
    /// `importlib.metadata` and `importlib.resources`), `pkgutil`, `zipimport` or `site`; an
    /// import hook or the importer cache (`meta_path`, `path_hooks`, `path_importer_cache` on any
    /// receiver) or an item of one; a finder the importer cache holds.
    Machinery,
}

/// A value that may be a protected object, and the last name that reaches it, when one does
/// (`invalidate_caches`, `insert`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Protected<'a> {
    object: Object,
    member: Option<&'a str>,
}

/// Where a protected value goes (`Walker::protected_use`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Use<'a> {
    /// Read: nothing of it goes on.
    Read,
    /// The expression around it is a protected value too: its own use decides.
    Inner,
    /// Changed: an attribute or a key of it stored, deleted or patched (the name, when a literal
    /// gives it), or a member of it called that changes it.
    Changed(Option<&'a str>),
    /// Handed on where no read accounts for it.
    Handed,
}

/// The import hooks and the importer cache: an attribute of these names, on any receiver, is the
/// import system's (round 11).
const HOOKS: [&str; 3] = ["meta_path", "path_hooks", "path_importer_cache"];

/// The limit rows (`emit_limit`) the import-system rule writes through its row lists: a row that
/// starts with `%` is a limit site, not a value row.
const FRAME_REACHED: &str =
    "a change made through the frame, module or referrers it returns is not seen";
const MODULES_REMOVED: &str = "a removal or restoration of a `sys.modules` entry is not read";
const PATH_CHANGED: &str = "the reading keeps the repository layout whatever `sys.path` holds";

/// A body that importing the file does not run by itself, where limit 9 reads a module value
/// handed on as a limit site and not as a change of any module.
#[derive(Clone, Copy)]
enum HandedIn {
    Function,
    MainBlock,
}

impl HandedIn {
    /// What the reading does not follow, for the limit site.
    fn what(self) -> &'static str {
        match self {
            Self::Function => {
                "handed on in a function body: what the recipient does with it is not followed"
            }
            Self::MainBlock => {
                "handed on in an `if __name__ == \"__main__\":` block: what the recipient does with it is not followed"
            }
        }
    }
}

/// The methods that change a list in place (limit 11's `sys.path` sites).
const PATH_CHANGERS: [&str; 10] = [
    "append",
    "extend",
    "insert",
    "remove",
    "pop",
    "clear",
    "sort",
    "reverse",
    "__setitem__",
    "__iadd__",
];

/// Calls that reach a frame, a module or the objects that refer to a value (limit 9): a change
/// made through what they return is not seen.
const FRAME_CALLS: [&str; 6] = [
    "sys._getframe",
    "inspect.currentframe",
    "inspect.stack",
    "inspect.getmodule",
    "gc.get_referrers",
    "gc.get_referents",
];

/// The calls of a member of shared import machinery that change it (ruling A): the mutating
/// methods, a cache invalidation, a handler registration.
const MACHINERY_CHANGERS: [&str; 4] = ["invalidate_caches", "register", "__iadd__", "__ior__"];

/// The calls of a member of shared import machinery that return a finder the importer cache
/// holds (`PathFinder._path_importer_cache(d)`, `pkgutil.get_importer(p)`): what they return is
/// shared machinery too.
const CACHED_FINDERS: [&str; 2] = ["_path_importer_cache", "get_importer"];

/// The builtins the walker's own proofs trust, in every file, by name (ruling C): a visible
/// change of one may change any of them, so it is every first-party name (`+:*`).
/// `staticmethod`, `classmethod` and `property` are judged by the link where it trusts them
/// (`^builtin:NAME`); `__import__` is the import system's.
const TRUSTED_BUILTINS: [&str; 24] = [
    "__build_class__",
    "getattr",
    "hasattr",
    "setattr",
    "delattr",
    "vars",
    "globals",
    "locals",
    "isinstance",
    "issubclass",
    "len",
    "bool",
    "list",
    "tuple",
    "set",
    "frozenset",
    "sorted",
    "dict",
    "exec",
    "eval",
    "object",
    "type",
    "super",
    "dir",
];

/// The methods of a module's member that change it, through a module value (`Walker::follow`).
const MODULE_MUTATORS: [&str; 17] = [
    "append",
    "extend",
    "insert",
    "update",
    "add",
    "remove",
    "pop",
    "popitem",
    "clear",
    "sort",
    "reverse",
    "discard",
    "setdefault",
    "__setitem__",
    "__delitem__",
    "__setattr__",
    "__delattr__",
];

/// A binding the inventory found: the identity and how it binds.
type Found<'a> = (Identity<'a>, Bind<'a>);

/// What a use starts as (`Walker::start`).
#[derive(Clone, Debug)]
enum Start {
    /// A name the inventory binds, as its shape says (`Shape`).
    Value(Shape),
    /// A comprehension's variable: an item of its sources, and no value of its own.
    Variable(Shape),
    /// A class this file defines: it holds what its body binds.
    Class,
    /// A record: it holds its arguments.
    Record,
    /// An attribute of a class this file defines (a class index) that its body does not bind:
    /// it may be a base's, so every use escapes for the class and its bases of this file.
    Inherited(i64),
}

/// What a use of a name reaches through the attributes of a class this file defines
/// (`Walker::class_attribute`).
enum Chain<'a> {
    /// No class: the name itself.
    Name,
    /// A class.
    Class,
    /// An attribute of a class (its index).
    Attribute(i64, &'a str),
}

/// Where a use takes the value (`Walker::read_use`).
enum Outcome<'a> {
    /// Nothing of it goes on.
    Read,
    /// It escapes.
    Escape,
    /// Bound to module-level or class-body names (comma-separated) as an alias (T2).
    Alias(String),
    /// A record bound to a module-level name holds it, through these constructors (T3, T4).
    Record(String, Vec<String>),
    /// A module-level statement changes it in place through this call (T11): a mutation row.
    Changed(&'a ast::ExprCall),
}

/// Where a value sits in a call.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Position<'a> {
    Arg(usize),
    Keyword(Option<&'a str>),
}

/// The functions of `importlib`, `importlib.util`, `importlib.machinery`, `pkgutil`, `runpy`,
/// `pydoc` and `zipimport` whose documented job is to import or execute a module by name or
/// path, by last name: in a registration point a call of one, on any receiver and through an
/// import alias, or one read as a value, is a module access the reading cannot read (the item
/// reading's rule 2). The configured loaders (`import_module`, `__import__`) keep their literal
/// forms; `reload` of an alias as a statement too.
const ENTRY_POINTS: [&str; 26] = [
    "__import__",
    "import_module",
    "reload",
    "find_spec",
    "module_from_spec",
    "spec_from_file_location",
    "spec_from_loader",
    "exec_module",
    "create_module",
    "load_module",
    "_gcd_import",
    "_load",
    "_find_and_load",
    "_find_and_load_unlocked",
    "_load_unlocked",
    "_exec",
    "resolve_name",
    "walk_packages",
    "get_loader",
    "find_loader",
    "get_importer",
    "run_module",
    "run_path",
    "locate",
    "importfile",
    "safeimport",
];

/// Where a node sits: its scope, the def whose header holds it (-1 = none), the flags of the
/// enclosing statements, and whether it is inside the body of `if __name__ == "__main__":`. That
/// last one is for limit 9 alone (`HandedIn`), so no row carries it.
#[derive(Clone, Copy)]
struct At {
    scope: i64,
    header: i64,
    flags: u32,
    main_block: bool,
}

impl At {
    fn site(self, (l, c): (i64, i64)) -> Site {
        Site {
            scope: self.scope,
            header: self.header,
            l,
            c,
            flags: self.flags,
        }
    }
}

/// Everything one walk collects. Derived-name candidates still need `derive::Derivation`.
#[derive(Default)]
pub(crate) struct Walk {
    pub imports: Vec<Import>,
    pub assigns: Vec<Assign>,
    /// Use sites of import-bound names.
    pub refs: Vec<Ref>,
    /// Loads that become `derived` rows once their name is derived.
    pub candidates: Vec<Ref>,
    pub calls: Vec<WatchedCall>,
    pub computed: Vec<Computed>,
    pub strs: Vec<DottedStr>,
    pub tags: Vec<Tag>,
    pub watched: Vec<WatchedKey>,
    pub escapes: Vec<Tag>,
    pub mentions: Vec<Tag>,
    pub branches: Vec<Branch>,
    pub uses: Counts<UseKey>,
    pub callees: Counts<TextKey>,
    pub names: Counts<TextKey>,
    /// Every load of an import-bound name, by name, and the loads of it that sit in a literal.
    pub loads: Counts<TextKey>,
    pub listed: Counts<TextKey>,
    /// Statement flags by def index.
    pub def_flags: Vec<u32>,
    /// The functional `TypedDict`s the walk read as class declarations.
    pub typed_dicts: Vec<TypedDictClass>,
}

/// A functional `TypedDict` (`Name = TypedDict("Name", {"key": type})`): the class it declares,
/// as the class form would, with one annotated field per key. Where and how it is written (its
/// assignment's scope, flags and lines), the callee as its base and the call's keywords.
pub(crate) struct TypedDictClass {
    pub scope: i64,
    pub flags: u32,
    pub l: i64,
    pub c: i64,
    pub e: i64,
    pub name: String,
    pub base: Value,
    pub kw: Vec<Keyword>,
    /// Each field: its key, its type, and the key's line and column.
    pub fields: Vec<(String, Value, i64, i64)>,
}

/// The dunder attributes a module-value chain reads as plain attributes (`emit_module_value`): a
/// name, a docstring or a path, no namespace.
const PLAIN_DUNDERS: [&str; 6] = [
    "__name__",
    "__qualname__",
    "__module__",
    "__doc__",
    "__file__",
    "__path__",
];

/// The most rounds `Walker::settle` runs before it gives up on builtin types.
const MAX_SETTLE: usize = 64;

/// The most `calls` rows one call becomes over the values of the loops around it.
const MAX_LOOP_ROWS: usize = 64;

/// A `for` around the code being walked whose variable takes the values of a literal sequence:
/// the scope of the loop, the variable and each value as a shallow value.
struct LoopValues<'a> {
    scope: i64,
    name: &'a str,
    values: Vec<Value>,
}

/// A variable a `for`, a comprehension or a lambda around the code being walked binds, in its
/// scope, and what it takes (`Computed`).
struct ElementOf<'a> {
    scope: i64,
    variable: &'a str,
    from: Element<'a>,
}

#[derive(Clone, Copy)]
enum Element<'a> {
    /// Each item of the name a `for` or a comprehension loops over.
    Of(&'a str),
    /// Each string of a list or tuple of string literals in the loop's header.
    Strings,
    /// Anything else: a value the walk cannot name.
    Other,
}

#[expect(
    clippy::struct_excessive_bools,
    reason = "independent switches of one walk"
)]
pub(crate) struct Walker<'a, 'w> {
    src: &'a str,
    lines: &'w LineIndex,
    defs: &'w DefTable<'a>,
    bound: &'w Bound<'a>,
    stored: &'w HashSet<&'a str>,
    sequences: &'w Sequences<'a>,
    loops: Vec<LoopValues<'a>>,
    /// The variables of the loops, comprehensions and lambdas around the code being walked.
    elements: Vec<ElementOf<'a>>,
    /// The inventory: what each module-level and class-body binding identity is, by (scope,
    /// name), joined over every binding of it (`survey`, `settle`).
    identities: HashMap<(i64, &'a str), Shape>,
    /// The variables of the comprehensions around the code being walked, with their shapes
    /// (`comprehension_items`): a variable hides a module name of its spelling.
    items: Vec<(&'a str, Shape)>,
    /// The expressions around the node being walked, innermost last, each with the length of
    /// `path` when it was entered: a use climbs them (`climb`).
    stack: Vec<(&'a Expr, usize)>,
    /// The module-level names the inventory resolves to `sys.modules` (`from sys import modules
    /// as m`, `m2 = m`, `M = sys.modules`).
    modules_aliases: HashSet<&'a str>,
    /// The module-level names bound to `sys.modules` on positive evidence (`is_sys_modules`):
    /// a store into one is a store into it (family 2).
    sys_aliases: HashSet<&'a str>,
    /// The value of the module-level expression statement being walked, for T11's mutation row.
    statement: Option<&'a Expr>,
    /// What the file patches (`patched_names`).
    patched: Patched<'a>,
    /// Whether the file stores into a module the patch check cannot name (`survey`): every
    /// callee may be patched.
    patched_any: bool,
    /// The names the file binds, in any scope, by a plain assignment of a name an import binds
    /// or of another such name (`_g = _f`): they may hold a module object.
    name_aliases: HashSet<&'a str>,
    /// The module-level statements `name = other` outside any block, by name.
    top_aliases: HashMap<&'a str, &'a str>,
    /// The heads the file stores into (`Patched::heads` and `Patched::items`), each name
    /// assigned a name replaced by the name it reaches (`alias_target`).
    patched_heads: HashSet<&'a str>,
    /// Every binding the file makes in any scope by a form other than an import, by name and how
    /// many (`OtherBindings`): a callee with one has no unique, still-valid binding.
    others: HashMap<&'a str, usize>,
    /// The names of every parameter of every function and lambda of the file.
    parameters: HashSet<&'a str>,
    /// Whether the file star-imports anything.
    star_import: bool,
    /// The module-level names a use read relied on the binding of (a callee's head, an operand
    /// the inventory says is builtin-typed), collected while `read_use` runs: a binding of one
    /// from another file (`@` rows, read by the link) makes the read an escape.
    relied: RefCell<Vec<String>>,
    /// Whether the file star-imports a first-party module, which may bind any bare name.
    star_first_party: bool,
    /// The module's statements, for `literal_text`.
    suite: &'a [Stmt],
    /// Whether the file has code that may bind a module-level name with no assignment statement
    /// (`namespace_writers`): no module-level name then resolves a key (`bound_once`).
    namespace_writers: bool,
    /// Whether the file has code that may set its own `__name__` (`NamespaceWriters::sets_main_name`).
    sets_main_name: bool,
    /// The names bound to a module value, by scope (`follow`).
    computed: HashMap<(i64, &'a str), Tracked>,
    /// The names a `sys.modules` key was resolved through (`literal_text`), for the row that
    /// writes it (`keyed`): the link makes it any key when a file stores into one.
    key_names: RefCell<Vec<String>>,
    /// The names some binding in any scope binds to a protected object, or to an item of shared
    /// import machinery (a `for` or comprehension target over one): `protected_names`.
    protected_names: HashMap<&'a str, Protected<'a>>,
    /// The `for` statement whose iterable is being walked (`iter_modules_read`).
    for_stmt: Option<&'a ast::StmtFor>,
    /// The `!` rows written, by scope, text and, for a change of a module, line (`emit_value_row`).
    values_seen: HashSet<(i64, String, i64)>,
    /// The names each function declares `global`, by its scope (`emit_global`).
    globals: HashMap<i64, HashSet<String>>,
    /// What each scope binds of the names an import binds (`import_visible`).
    scopes: Scopes<'a>,
    config: &'w ExtractConfig,
    /// Whether any requested kind needs the expression walk.
    exprs: bool,
    enc: Encoder,
    path: Vec<Frame<'a>>,
    out: Walk,
}

impl<'a, 'w> Walker<'a, 'w> {
    pub(crate) fn new(
        src: &'a str,
        lines: &'w LineIndex,
        defs: &'w DefTable<'a>,
        bound: &'w Bound<'a>,
        stored: &'w HashSet<&'a str>,
        sequences: &'w Sequences<'a>,
        config: &'w ExtractConfig,
    ) -> Self {
        let out = Walk {
            def_flags: vec![0; defs.entries.len()],
            ..Walk::default()
        };
        Walker {
            src,
            lines,
            defs,
            bound,
            stored,
            sequences,
            loops: Vec::new(),
            elements: Vec::new(),
            identities: HashMap::new(),
            items: Vec::new(),
            stack: Vec::new(),
            modules_aliases: HashSet::new(),
            sys_aliases: HashSet::new(),
            statement: None,
            patched: Patched::default(),
            patched_any: false,
            name_aliases: HashSet::new(),
            top_aliases: HashMap::new(),
            patched_heads: HashSet::new(),
            others: HashMap::new(),
            parameters: HashSet::new(),
            star_import: false,
            relied: RefCell::new(Vec::new()),
            star_first_party: false,
            suite: &[],
            namespace_writers: false,
            sets_main_name: false,
            computed: HashMap::new(),
            protected_names: HashMap::new(),
            key_names: RefCell::new(Vec::new()),
            for_stmt: None,
            values_seen: HashSet::new(),
            globals: HashMap::new(),
            scopes: Scopes::default(),
            config,
            exprs: config.kinds.any(&EXPRESSION_KINDS),
            enc: Encoder::default(),
            path: Vec::new(),
            out,
        }
    }

    pub(crate) fn run(mut self, suite: &'a [Stmt]) -> Walk {
        self.suite = suite;
        let writers = NamespaceWriters::of(suite);
        self.namespace_writers = writers.found();
        self.sets_main_name = writers.sets_main_name();
        if self.wants_any(&[Kind::Escapes, Kind::Computed, Kind::Derived]) {
            self.bindings(suite);
        }
        if self.wants_any(&[Kind::Escapes, Kind::Computed]) {
            self.survey(suite);
        }
        if self.wants_any(&[Kind::Refs, Kind::Derived, Kind::Uses, Kind::Listed]) {
            self.scope_names(suite);
        }
        let module = At {
            scope: -1,
            header: -1,
            flags: 0,
            main_block: false,
        };
        self.body(suite, module);
        self.out
    }

    /// Every binding the file makes in any scope (`OtherBindings`), for the callee check.
    fn bindings(&mut self, suite: &'a [Stmt]) {
        let mut others = OtherBindings::default();
        others.visit_body(suite);
        self.others = others.counts;
        self.parameters = others.parameters;
        self.star_import = others.star;
    }

    /// The inventory alone, for the test against `CPython`'s symbol table: each module-level or
    /// class-body binding identity as (the class's dotted name, empty for the module; the name),
    /// sorted.
    pub(crate) fn inventory(mut self, suite: &'a [Stmt]) -> Vec<(String, String)> {
        self.bindings(suite);
        self.survey(suite);
        let mut out: Vec<(String, String)> = (self.identities.keys())
            .map(|(scope, name)| {
                let scope = if *scope == -1 {
                    String::new()
                } else {
                    self.class_path(*scope)
                };
                (scope, name.to_string())
            })
            .collect();
        out.sort();
        out
    }

    /// The inventory, the use reading's first responsibility: every binding of every name at
    /// module level, in class bodies, and of a module-level name from a class body or a function
    /// that declares it `global`, by every form of the Language Reference's list ("Binding of
    /// names"); each binding identity's shape (`Shape`), joined over its bindings; the names that
    /// stand for `sys.modules`; what the file patches; a first-party star import.
    fn survey(&mut self, suite: &'a [Stmt]) {
        self.patched = patched_names(suite);
        let mut bindings = ValueBindings::default();
        bindings.visit_body(suite);
        // The names assigned, in any scope, a name an import binds or another such name: they
        // may hold a module object.
        let assigned: Vec<(&'a str, &'a str)> = (bindings.pairs.iter())
            .filter_map(|(name, value)| value.as_name_expr().map(|v| (*name, v.id.as_str())))
            .collect();
        loop {
            let before = self.name_aliases.len();
            for (name, value) in &assigned {
                if self.bound.contains_key(value) || self.name_aliases.contains(value) {
                    self.name_aliases.insert(name);
                }
            }
            if self.name_aliases.len() == before {
                break;
            }
        }
        for stmt in suite {
            if let Stmt::Assign(a) = stmt
                && let Expr::Name(value) = &*a.value
            {
                for target in a.targets.iter().filter_map(Expr::as_name_expr) {
                    self.top_aliases
                        .insert(target.id.as_str(), value.id.as_str());
                }
            }
        }
        let mut unknown = false;
        let heads: Vec<&'a str> = (self.patched.heads.iter())
            .chain(self.patched.items.iter())
            .copied()
            .collect();
        for head in heads {
            match self.alias_target(head, 0) {
                Aliased::No => {
                    self.patched_heads.insert(head);
                }
                Aliased::To(target) => {
                    self.patched_heads.insert(target);
                }
                Aliased::Unknown => unknown = true,
            }
        }
        self.patched_any = unknown || self.patches_unnamed(suite);
        let mut found: Vec<Found<'a>> = Vec::new();
        self.survey_body(suite, -1, &HashSet::new(), &mut found);
        self.settle(found);
        loop {
            let before = self.sys_aliases.len();
            for stmt in suite {
                if let Stmt::Assign(a) = stmt
                    && let [Expr::Name(name)] = a.targets.as_slice()
                    && self.is_sys_modules(&a.value, -1)
                {
                    self.sys_aliases.insert(name.id.as_str());
                }
            }
            if self.sys_aliases.len() == before {
                break;
            }
        }
        self.protected_names(suite);
    }

    /// The names any binding of the file, in any scope, binds to a protected object
    /// (`protected`), or to an item of shared import machinery (a `for` or comprehension target
    /// over one), to a fixpoint: a use of such a name anywhere is a use of the object (round 11,
    /// ruling A's "follow the object through aliases"). By name, not by scope, so a binding in
    /// any scope counts for every use.
    fn protected_names(&mut self, suite: &'a [Stmt]) {
        let mut bindings = ValueBindings::default();
        bindings.visit_body(suite);
        loop {
            let before = self.protected_names.len();
            for (name, value) in &bindings.pairs {
                if let Some(protected) = self.protected(value, -1) {
                    self.protected_names.entry(name).or_insert(protected);
                }
            }
            for (name, iterable) in &bindings.items {
                if self.protected(iterable, -1).map(|p| p.object) == Some(Object::Machinery) {
                    let item = Protected {
                        object: Object::Machinery,
                        member: None,
                    };
                    self.protected_names.entry(name).or_insert(item);
                }
            }
            if self.protected_names.len() == before {
                break;
            }
        }
    }

    /// Whether the file stores into a module object the patch check cannot name, so any module
    /// may be patched: one reached by no name or through `__self__` or `__globals__`
    /// (`Patched::builtins`); a builtin's attribute (`len.x = f`, a builtin's `__self__` is
    /// `builtins`); a name the file binds to a module object (`module_objects`); or a subscript
    /// store into an imported `__dict__` or `__globals__` (`from builtins import __dict__`).
    fn patches_unnamed(&self, suite: &'a [Stmt]) -> bool {
        if self.patched.builtins {
            return true;
        }
        let objects = module_objects(suite);
        let builtin_object = |head: &str| {
            !self.star_import
                && !self.bound.contains_key(head)
                && !self.others.contains_key(head)
                && !self.parameters.contains(head)
        };
        let through_dict = |head: &str| {
            self.bound
                .get(head)
                .and_then(super::defs::Binding::origin)
                .is_some_and(|origin| {
                    origin.ends_with(".__dict__") || origin.ends_with(".__globals__")
                })
        };
        (self.patched_heads.iter())
            .any(|head| objects.contains(head) || builtin_object(head) || through_dict(head))
    }

    /// What a name a store goes through stands for (t30's ruling, round 8b): a name the file
    /// assigns a name that may hold a module (`_g = _f`, or a chain of such) is the name the
    /// chain reaches, when every
    /// link is the name's only binding in the file, a module-level statement outside any block,
    /// and the chain ends at a name an import binds (and nothing else does) or a class or def
    /// the module binds once. Any other chain is `Unknown`: the file may patch any module.
    fn alias_target(&self, head: &'a str, depth: usize) -> Aliased<'a> {
        if !self.name_aliases.contains(head) {
            return Aliased::No;
        }
        let only = self.others.get(head) == Some(&1) && !self.bound.contains_key(head);
        let (Some(&value), true) = (self.top_aliases.get(head), only) else {
            return Aliased::Unknown;
        };
        if depth > 16 {
            return Aliased::Unknown;
        }
        if self.bound.contains_key(value) {
            return if self.others.contains_key(value) {
                Aliased::Unknown
            } else {
                Aliased::To(value)
            };
        }
        match self.alias_target(value, depth + 1) {
            Aliased::No => {
                let defined = (self.defs.entries.iter()).any(|entry| {
                    entry.parent == -1
                        && match entry.node {
                            DefNode::Func(f) => f.name.as_str() == value,
                            DefNode::Class(c) => c.name.as_str() == value,
                        }
                });
                if defined && self.others.get(value) == Some(&1) {
                    Aliased::To(value)
                } else {
                    Aliased::Unknown
                }
            }
            reached => reached,
        }
    }

    /// The bindings of one module-level or class body (`scope`) and the blocks in it; `global`
    /// holds the names a class body declares global, which it binds at module level.
    fn survey_body(
        &mut self,
        suite: &'a [Stmt],
        scope: i64,
        global: &HashSet<&'a str>,
        found: &mut Vec<Found<'a>>,
    ) {
        for stmt in suite {
            let mut positive: Vec<(&'a str, Bind<'a>)> = Vec::new();
            match stmt {
                Stmt::Assign(a) => {
                    for target in &a.targets {
                        if let Expr::Name(name) = target {
                            positive.push((name.id.as_str(), Bind::Value(&a.value, scope)));
                        }
                    }
                    if let [Expr::Name(name)] = a.targets.as_slice()
                        && scope == -1
                        && self.is_modules(&a.value)
                    {
                        self.modules_aliases.insert(name.id.as_str());
                    }
                }
                Stmt::AnnAssign(a) => {
                    if let (Expr::Name(name), Some(value)) = (&*a.target, a.value.as_deref()) {
                        positive.push((name.id.as_str(), Bind::Value(value, scope)));
                    }
                }
                Stmt::AugAssign(a) => {
                    if let Expr::Name(name) = &*a.target {
                        let bind = if matches!(a.op, ast::Operator::Add | ast::Operator::BitOr) {
                            Bind::Augment(&a.value, scope)
                        } else {
                            Bind::Opaque
                        };
                        positive.push((name.id.as_str(), bind));
                    }
                }
                Stmt::For(f) => {
                    let mut names = Vec::new();
                    target_names(&f.target, &mut names);
                    for name in names {
                        positive.push((name, Bind::Items(&f.iter, scope)));
                    }
                }
                Stmt::ImportFrom(i) => {
                    let module = i
                        .module
                        .as_ref()
                        .map_or("", ruff_python_ast::Identifier::as_str);
                    let star = i.names.iter().any(|alias| alias.name.as_str() == "*");
                    if star && (i.level > 0 || self.config.is_first_party(module)) {
                        self.star_first_party = true;
                    }
                }
                Stmt::FunctionDef(f) => {
                    Self::survey_function(&f.body, false, &mut Vec::new(), found);
                }
                _ => {}
            }
            let mut bound = Vec::new();
            statement_bindings(stmt, &mut bound);
            for name in bound {
                let bind = match positive.iter().position(|(n, _)| *n == name) {
                    Some(at) => positive.swap_remove(at).1,
                    None => Bind::Opaque,
                };
                let at = if global.contains(name) { -1 } else { scope };
                found.push(((at, name), bind));
            }
            for body in nested_bodies(stmt) {
                self.survey_body(body, scope, global, found);
            }
            if let Stmt::ClassDef(class) = stmt {
                let idx = self.defs.idx(DefNode::Class(class)) as i64;
                let declared = declared_global(&class.body);
                self.survey_body(&class.body, idx, &declared, found);
            }
        }
    }

    /// The module-level names a function body (`class_body` false) or a class body inside a
    /// function binds under `global`, at any depth: each binding identity of the module's name
    /// becomes one the reading cannot read. `outer` holds the names the enclosing functions
    /// declare global, for a nested function that names them `nonlocal` (it binds the outer
    /// function's name, which is the module's). The functions and classes it holds are read the
    /// same way.
    fn survey_function(
        body: &'a [Stmt],
        class_body: bool,
        outer: &mut Vec<&'a str>,
        found: &mut Vec<Found<'a>>,
    ) {
        let declared = declared_global(body);
        let nonlocal = declared_nonlocal(body);
        let enclosing: HashSet<&'a str> = outer.iter().copied().collect();
        let reaches = |name: &str| {
            declared.contains(name)
                || (!class_body && nonlocal.contains(name) && enclosing.contains(name))
        };
        let mut stack: Vec<&'a [Stmt]> = vec![body];
        while let Some(suite) = stack.pop() {
            for stmt in suite {
                let mut bound = Vec::new();
                statement_bindings(stmt, &mut bound);
                for name in bound.into_iter().filter(|name| reaches(name)) {
                    found.push(((-1, name), Bind::Opaque));
                }
                stack.extend(nested_bodies(stmt));
                let before = outer.len();
                if !class_body {
                    outer.extend(declared.iter().copied());
                }
                match stmt {
                    Stmt::FunctionDef(f) => Self::survey_function(&f.body, false, outer, found),
                    Stmt::ClassDef(c) => Self::survey_function(&c.body, true, outer, found),
                    _ => {}
                }
                outer.truncate(before);
            }
        }
    }

    /// The kind of an expression where `scope` reads it, with the comprehension variables `env`
    /// around it: the one function that gives every expression its kind, at a binding (the
    /// inventory, `settle`) and at a use (`climb`) alike. A name is what the inventory says and
    /// one of its own sources (`name_kind`); a class attribute is never builtin-typed
    /// (`attribute_kind`); a record constructor's call is a record; a literal, a display or a
    /// comprehension is builtin-typed; any other expression is what it keeps of its
    /// sub-expressions (`step`), else a value of no name that is not builtin-typed.
    fn kind_of(&self, expr: &'a Expr, scope: i64, env: &[(&'a str, Shape)]) -> Shape {
        match expr {
            Expr::Name(name) => return self.name_kind(name.id.as_str(), scope, env),
            Expr::Attribute(_) => {
                if let Some((class, attribute)) = self.class_chain(expr) {
                    return self.attribute_kind(class, attribute);
                }
            }
            Expr::Call(call) if self.record_callee(&callee_text(call)) => {
                return Shape {
                    record: true,
                    ..Shape::fresh(false)
                };
            }
            Expr::ListComp(c) => {
                return self.comprehension_kind(expr, &[&c.elt], &c.generators, scope, env);
            }
            Expr::SetComp(c) => {
                return self.comprehension_kind(expr, &[&c.elt], &c.generators, scope, env);
            }
            Expr::Generator(c) => {
                return self.comprehension_kind(expr, &[&c.elt], &c.generators, scope, env);
            }
            Expr::DictComp(c) => {
                let parts: Vec<&'a Expr> = c.key.iter().map(|k| &**k).chain([&*c.value]).collect();
                return self.comprehension_kind(expr, &parts, &c.generators, scope, env);
            }
            Expr::If(conditional) => {
                // As the loop below, with each branch's kind read once: `step` would read the
                // other branch again for each, which doubles the work per nested conditional.
                let body = self.kind_of(&conditional.body, scope, env);
                let orelse = self.kind_of(&conditional.orelse, scope, env);
                let kept = [
                    Self::branch_kept(&body, &orelse),
                    Self::branch_kept(&orelse, &body),
                ];
                let kept = kept
                    .into_iter()
                    .flatten()
                    .reduce(|kept, step| kept.join(&step));
                return kept.unwrap_or_else(|| Shape::fresh(false));
            }
            _ => {}
        }
        let literal = matches!(
            expr,
            Expr::StringLiteral(_)
                | Expr::BytesLiteral(_)
                | Expr::NumberLiteral(_)
                | Expr::BooleanLiteral(_)
                | Expr::NoneLiteral(_)
                | Expr::EllipsisLiteral(_)
                | Expr::FString(_)
                | Expr::TString(_)
                | Expr::List(_)
                | Expr::Tuple(_)
                | Expr::Set(_)
                | Expr::Dict(_)
        );
        let mut kept: Option<Shape> = None;
        for child in contributors(expr) {
            let kind = self.kind_of(child, scope, env);
            if let Some(step) = self.step(expr, child, &kind, scope, env) {
                kept = Some(match kept {
                    Some(kept) => kept.join(&step),
                    None => step,
                });
            }
        }
        match kept {
            Some(kept) if literal => Shape::fresh(true).join(&kept),
            Some(kept) => kept,
            None => Shape::fresh(literal),
        }
    }

    /// A name's kind: a comprehension variable's (`env`), or what the inventory says the
    /// identity is (`shape_of`) with the name itself among its sources. Read in a class body, the
    /// module's name is a source too: the body reads it until it binds its own. A name an import
    /// binds, or one the file does not bind, is a value of no name.
    fn name_kind(&self, id: &'a str, scope: i64, env: &[(&'a str, Shape)]) -> Shape {
        if let Some((_, shape)) = env.iter().rev().find(|(variable, _)| *variable == id) {
            return shape.clone();
        }
        if self.bound.contains_key(id) {
            return Shape::fresh(false);
        }
        let Some(shape) = self.shape_of(scope, id) else {
            return Shape::fresh(false);
        };
        let mut sources = vec![(id.to_string(), scope)];
        if scope != -1 && self.identities.contains_key(&(-1, id)) {
            sources.push((id.to_string(), -1));
        }
        sources.extend(shape.sources.iter().cloned());
        sources.sort();
        sources.dedup();
        Shape { sources, ..shape }
    }

    /// A class attribute's kind (`Class.ATTR`, a class index and the attribute): what the class
    /// body binds, with the attribute among its sources. Its exact type relies on the body being
    /// the class (`Shape::relies`): a decorator, a metaclass or a store may replace what the
    /// body binds, so the link keeps a read that relies on it only from a stable class.
    fn attribute_kind(&self, class: i64, attribute: &str) -> Shape {
        let Some(shape) = self.identities.get(&(class, attribute)) else {
            return Shape::fresh(false);
        };
        let path = format!("{}.{attribute}", self.class_path(class));
        let mut sources = vec![(path.clone(), -1)];
        sources.extend(shape.sources.iter().cloned());
        sources.sort();
        sources.dedup();
        let mut relies = vec![path];
        relies.extend(shape.relies.iter().cloned());
        relies.sort();
        relies.dedup();
        Shape {
            sources,
            relies,
            ..shape.clone()
        }
    }

    /// A comprehension's kind: builtin-typed, holding its element's items. Each generator's
    /// variables are items of what it iterates, the first iterable read where the comprehension
    /// sits.
    fn comprehension_kind(
        &self,
        expr: &'a Expr,
        parts: &[&'a Expr],
        generators: &'a [ast::Comprehension],
        scope: i64,
        env: &[(&'a str, Shape)],
    ) -> Shape {
        let mut env = env.to_vec();
        for generator in generators {
            let iterated = self.kind_of(&generator.iter, scope, &env);
            let mut names = Vec::new();
            target_names(&generator.target, &mut names);
            for name in names {
                env.push((name, Shape::item_of(&iterated.sources)));
            }
        }
        let mut out = Shape::fresh(true);
        for part in parts {
            let kind = self.kind_of(part, scope, &env);
            if let Some(step) = self.step(expr, part, &kind, scope, &env) {
                out = out.join(&step);
            }
        }
        out
    }

    /// What a conditional keeps of one branch of kind `kind` (`step`), the other branch being of
    /// kind `other`.
    fn branch_kept(kind: &Shape, other: &Shape) -> Option<Shape> {
        if kind.part != Part::Whole || kind.item || other.item {
            return None;
        }
        let relies = Shape::holding(true, &[]).join(kind).join(other).relies;
        Some(Shape {
            exact: kind.exact && other.exact,
            item: false,
            record: false,
            part: Part::Whole,
            sources: kind.sources.clone(),
            relies,
        })
    }

    /// What an expression keeps of one of its sub-expressions (`child`, of kind `kind`), the one
    /// rule the inventory and the use reading both follow. None when it keeps nothing of it: the
    /// child is then consumed there (`consume`).
    /// - An index of a builtin-typed value is an item of its sources, a slice a builtin-typed
    ///   copy of them; of anything else, nothing (its `__getitem__` may give anything).
    /// - `copy()`, `keys()`, `values()`, `items()` of a builtin-typed value are builtin-typed
    ///   copies, `get(...)` and `pop(...)` items.
    /// - `__name__`, `__qualname__`, `__module__` and `__doc__` hold no reference into a
    ///   namespace: the result follows as an item of the same sources. Any other attribute keeps
    ///   nothing.
    /// - `*X` of a builtin-typed value in a list or tuple display: the display holds its
    ///   items (T1). `X + D`, X builtin-typed and D a list or tuple display: a new list of X's
    ///   items (T13).
    /// - A conditional keeps either branch when neither is an item, builtin-typed only when both
    ///   are (the alias rows of a name bound to it are `read_value`'s).
    /// - A comprehension keeps its element when the element is an item: it holds such items.
    fn step(
        &self,
        parent: &'a Expr,
        child: &'a Expr,
        kind: &Shape,
        scope: i64,
        env: &[(&'a str, Shape)],
    ) -> Option<Shape> {
        let is = |slot: &Expr| std::ptr::eq(slot, child);
        let whole = kind.part == Part::Whole;
        match parent {
            Expr::Subscript(s) if is(&s.value) && s.ctx.is_load() && whole && kind.exact => {
                Some(if s.slice.is_slice_expr() {
                    Shape::copy_of(kind)
                } else {
                    Shape::item_of(&kind.sources)
                })
            }
            Expr::Attribute(a) if is(&a.value) && a.ctx.is_load() && whole => {
                match a.attr.as_str() {
                    "__name__" | "__qualname__" | "__module__" | "__doc__" => {
                        // An item's attribute read runs its metaclass's `__getattribute__`
                        // (round 11, the audit): the item proof.
                        if kind.item {
                            self.needs_items();
                        }
                        Some(Shape::item_of(&kind.sources))
                    }
                    "copy" | "keys" | "values" | "items" if kind.exact => Some(Shape {
                        part: Part::Copier,
                        ..kind.clone()
                    }),
                    "get" | "pop" if kind.exact => Some(Shape {
                        part: Part::Picker,
                        ..kind.clone()
                    }),
                    _ => None,
                }
            }
            Expr::Call(call) if is(&call.func) => {
                let args = call.arguments.args.len();
                let no_keywords = call.arguments.keywords.is_empty();
                match kind.part {
                    Part::Copier if args == 0 && no_keywords => Some(Shape::copy_of(kind)),
                    Part::Picker if args <= 2 && no_keywords && !has_star_arguments(call) => {
                        Some(Shape::item_of(&kind.sources))
                    }
                    _ => None,
                }
            }
            Expr::Starred(s) if is(&s.value) && whole && kind.exact => Some(Shape {
                part: Part::Star,
                ..kind.clone()
            }),
            Expr::List(_) | Expr::Tuple(_) if kind.part == Part::Star => Some(Shape::copy_of(kind)),
            Expr::BinOp(binary)
                if binary.op == ast::Operator::Add && whole && kind.exact && !kind.item =>
            {
                let other = if is(&binary.left) {
                    &binary.right
                } else if is(&binary.right) {
                    &binary.left
                } else {
                    return None;
                };
                matches!(&**other, Expr::List(_) | Expr::Tuple(_)).then(|| Shape::copy_of(kind))
            }
            Expr::If(conditional) if is(&conditional.body) || is(&conditional.orelse) => {
                let other = if is(&conditional.body) {
                    &conditional.orelse
                } else {
                    &conditional.body
                };
                Self::branch_kept(kind, &self.kind_of(other, scope, env))
            }
            Expr::ListComp(c) if is(&c.elt) => Self::element_kept(kind),
            Expr::SetComp(c) if is(&c.elt) => Self::element_kept(kind),
            Expr::Generator(c) if is(&c.elt) => Self::element_kept(kind),
            Expr::DictComp(c) if is(&c.value) || c.key.as_deref().is_some_and(is) => {
                Self::element_kept(kind)
            }
            _ => None,
        }
    }

    /// A comprehension's element it keeps: an item, whose sources the comprehension holds.
    fn element_kept(kind: &Shape) -> Option<Shape> {
        (kind.part == Part::Whole && kind.item).then(|| Shape::holding(true, &kind.sources))
    }

    /// The class attribute a chain of a class this file defines names (`Reg.WORKFLOWS`,
    /// `Outer.Inner.ATTR`), as the identity (class scope, attribute).
    fn class_chain(&self, value: &'a Expr) -> Option<(i64, &'a str)> {
        let Expr::Attribute(attribute) = value else {
            return None;
        };
        let owner = match &*attribute.value {
            Expr::Name(head) => self.class_in(-1, head.id.as_str())?,
            inner @ Expr::Attribute(_) => {
                let (parent, name) = self.class_chain(inner)?;
                self.class_in(parent, name)?
            }
            _ => return None,
        };
        Some((owner, attribute.attr.as_str()))
    }

    /// The dotted name of a class this file defines, from the module (`Outer.Inner`).
    fn class_path(&self, mut class: i64) -> String {
        let mut parts = Vec::new();
        while class >= 0 {
            let entry = &self.defs.entries[class as usize];
            if let DefNode::Class(c) = entry.node {
                parts.push(c.name.as_str());
            }
            class = entry.parent;
        }
        parts.reverse();
        parts.join(".")
    }

    /// Gives each identity its shape: the join of `kind_of` over its bindings, to a fixpoint from
    /// "builtin-typed, no source" (the greatest assignment that is builtin-typed, the least set
    /// of sources). `kind_of` only lowers exactness and adds sources as the shapes it reads do,
    /// so the loop ends; a cap makes every identity not builtin-typed.
    fn settle(&mut self, found: Vec<Found<'a>>) {
        let mut bindings: HashMap<Identity<'a>, Vec<Bind<'a>>> = HashMap::new();
        for (identity, bind) in found {
            bindings.entry(identity).or_default().push(bind);
        }
        self.identities = (bindings.keys())
            .map(|identity| (*identity, Shape::fresh(true)))
            .collect();
        for _ in 0..MAX_SETTLE {
            let next: HashMap<Identity<'a>, Shape> = (bindings.iter())
                .map(|(identity, binds)| {
                    let mut shape = self.bind_kind(&binds[0]);
                    for bind in &binds[1..] {
                        shape = shape.join(&self.bind_kind(bind));
                    }
                    shape.sources.sort();
                    shape.sources.dedup();
                    shape.relies.sort();
                    shape.relies.dedup();
                    (*identity, shape)
                })
                .collect();
            if next == self.identities {
                return;
            }
            self.identities = next;
        }
        for shape in self.identities.values_mut() {
            shape.exact = false;
        }
    }

    /// What one binding makes its identity (`Bind`), by `kind_of`.
    fn bind_kind(&self, bind: &Bind<'a>) -> Shape {
        match bind {
            Bind::Value(value, scope) => self.kind_of(value, *scope, &[]).bound(),
            Bind::Items(iter, scope) => Shape::item_of(&self.kind_of(iter, *scope, &[]).sources),
            Bind::Augment(value, _) if builtin_literal(value) => Shape::fresh(true),
            Bind::Augment(value, scope) => {
                Shape::holding(false, &self.kind_of(value, *scope, &[]).sources)
            }
            Bind::Opaque => Shape::fresh(false),
        }
    }

    /// What one module-level or class-body identity is, read from `scope`: in a class body the
    /// class's own binding joined with the module's (the less safe wins); None when neither
    /// binds it.
    fn shape_of(&self, scope: i64, name: &str) -> Option<Shape> {
        let module = self.identities.get(&(-1, name));
        let own = (scope != -1)
            .then(|| self.identities.get(&(scope, name)))
            .flatten();
        match (own, module) {
            (Some(own), Some(module)) => Some(own.join(module)),
            (own, module) => own.or(module).cloned(),
        }
    }

    fn wants(&self, kind: Kind) -> bool {
        self.config.kinds.has(kind)
    }

    fn wants_any(&self, kinds: &[Kind]) -> bool {
        self.config.kinds.any(kinds)
    }

    /// A value tree under the assignment budget.
    fn value(&mut self, expr: Option<&Expr>, typed: bool) -> Value {
        self.enc.value(expr, typed, MAX_NODES, self.src)
    }

    // ---- traversal ----------------------------------------------------------------------

    fn child(&mut self, frame: Frame<'a>, expr: &'a Expr, at: At) {
        if !self.exprs {
            return;
        }
        self.path.push(frame);
        self.expr(expr, at);
        self.path.pop();
    }

    fn opt_child(&mut self, frame: Frame<'a>, expr: Option<&'a Expr>, at: At) {
        if let Some(e) = expr {
            self.child(frame, e, at);
        }
    }

    fn body(&mut self, stmts: &'a [Stmt], at: At) {
        for stmt in stmts {
            self.stmt(stmt, at);
        }
    }

    fn inner(at: At, flag: u32) -> At {
        At {
            flags: at.flags | flag,
            ..at
        }
    }

    /// The values a `for` binds its variable to, when it is a plain name the body does not bind
    /// again and the iterable is a literal sequence (`loops.rs`).
    fn loop_values(&self, f: &'a ast::StmtFor, at: At) -> Option<LoopValues<'a>> {
        if !self.wants(Kind::Calls) {
            return None;
        }
        let Expr::Name(target) = &*f.target else {
            return None;
        };
        let elts = match &*f.iter {
            Expr::Name(seq) => {
                let start = f.range.start().to_u32();
                self.sequences.visible(seq.id.as_str(), at.scope, start)?
            }
            iter => literal_elements(iter)?,
        };
        let name = target.id.as_str();
        if elts.is_empty() || rebinds(&f.body, name, self.defs) {
            return None;
        }
        let values = elts.iter().map(|e| self.enc.shallow(e, self.src)).collect();
        Some(LoopValues {
            scope: at.scope,
            name,
            values,
        })
    }

    /// Whether the node being walked runs later than the statement around it: in a lambda or
    /// a comprehension.
    fn deferred(&self) -> bool {
        self.path.iter().any(|frame| {
            matches!(frame, Frame::Step(step) if *step == "lambda" || step.starts_with("comp:"))
        })
    }

    /// `row` once per combination of the values of the loops around it whose variable it
    /// passes as a whole argument; `row` alone when there is none, or too many combinations.
    fn loop_rows(&self, row: WatchedCall, scope: i64) -> Vec<WatchedCall> {
        if self.loops.is_empty() || self.deferred() {
            return vec![row];
        }
        let passes = |name: &str| {
            let chain = |v: &Value| matches!(v, Value::Chain(c) if c == name);
            row.args.iter().any(chain) || row.kws.iter().any(|k| chain(&k.1))
        };
        let used: Vec<&LoopValues> = self
            .loops
            .iter()
            .filter(|l| l.scope == scope && passes(l.name))
            .collect();
        let combinations = used.iter().map(|l| l.values.len()).product::<usize>();
        if used.is_empty() || combinations > MAX_LOOP_ROWS {
            return vec![row];
        }
        let mut rows = vec![row];
        for bound in used {
            let swap = |v: &mut Value, value: &Value| {
                if matches!(v, Value::Chain(c) if c == bound.name) {
                    *v = value.clone();
                }
            };
            rows = rows
                .iter()
                .flat_map(|row| {
                    bound.values.iter().map(move |value| {
                        let mut one = row.clone();
                        one.args.iter_mut().for_each(|v| swap(v, value));
                        one.kws.iter_mut().for_each(|k| swap(&mut k.1, value));
                        one
                    })
                })
                .collect();
        }
        rows
    }

    /// Assignments get a row at module and class scope only.
    fn emits_assign(&self, scope: i64) -> bool {
        self.wants(Kind::Assigns) && (scope == -1 || self.defs.is_class(scope))
    }

    /// A functional `TypedDict` where the walk records assignments, read as the class it declares:
    /// one target name, a callee whose last name is `TypedDict`, and fields that are a dict literal
    /// of string keys with no dot. Any other form stays an assignment.
    fn typed_dict(&mut self, a: &'a ast::StmtAssign, at: At) -> Option<TypedDictClass> {
        if !self.emits_assign(at.scope) || !self.wants(Kind::Defs) {
            return None;
        }
        let [Expr::Name(target)] = a.targets.as_slice() else {
            return None;
        };
        let Expr::Call(call) = &*a.value else {
            return None;
        };
        let last = match &*call.func {
            Expr::Name(name) => name.id.as_str(),
            Expr::Attribute(attr) => attr.attr.as_str(),
            _ => return None,
        };
        let [_, Expr::Dict(dict)] = &*call.arguments.args else {
            return None;
        };
        if last != "TypedDict" {
            return None;
        }
        let mut fields = Vec::new();
        for item in &dict.items {
            let Some(Expr::StringLiteral(key)) = &item.key else {
                return None;
            };
            let key = key.value.to_str();
            if key.contains('.') {
                return None;
            }
            let (l, c) = self.lines.pos(item.key.as_ref()?.range().start());
            let ann = self.value(Some(&item.value), true);
            fields.push((key.to_string(), ann, l, c));
        }
        let mut kw = Vec::new();
        for k in &call.arguments.keywords {
            kw.push(Keyword(keyword_name(k), self.value(Some(&k.value), false)));
        }
        let (l, c) = self.lines.pos(a.range.start());
        Some(TypedDictClass {
            scope: at.scope,
            flags: at.flags,
            l,
            c,
            e: self.lines.line(a.range.end()),
            name: target.id.to_string(),
            base: self.value(Some(&call.func), false),
            kw,
            fields,
        })
    }

    #[expect(clippy::too_many_lines, reason = "one arm per kind of syntax node")]
    fn stmt(&mut self, stmt: &'a Stmt, at: At) {
        match stmt {
            Stmt::FunctionDef(f) => {
                self.definition(&f.name, at);
                self.visit_def(DefNode::Func(f), at);
            }
            Stmt::ClassDef(c) => {
                self.definition(&c.name, at);
                self.visit_def(DefNode::Class(c), at);
            }
            Stmt::Import(i) => {
                for alias in &i.names {
                    self.push_import(alias, at, Some(alias.name.as_str()), 0, None);
                }
            }
            Stmt::ImportFrom(i) => {
                let module = i.module.as_ref().map(ruff_python_ast::Identifier::as_str);
                for alias in &i.names {
                    let name = Some(alias.name.as_str());
                    self.push_import(alias, at, module, i.level, name);
                }
            }
            Stmt::Assign(a) => {
                let declared = self.class_globals(at.scope);
                let global = |target: &&Expr| matches!(target, Expr::Name(name) if declared.contains(name.id.as_str()));
                if let Some(declared) = self.typed_dict(a, at) {
                    self.out.typed_dicts.push(declared);
                } else if self.emits_assign(at.scope) {
                    // A class body's `global` names bind at module level (round 11, family 11).
                    let (globals, own): (Vec<&Expr>, Vec<&Expr>) =
                        a.targets.iter().partition(global);
                    if !own.is_empty() {
                        let t = own.iter().map(|t| self.value(Some(t), false)).collect();
                        let v = self.enc.assigned(Some(&a.value), self.src);
                        self.emit_assign(stmt, at, "=".to_string(), t, None, v);
                    }
                    self.emit_global(stmt, at, &globals, Some(&a.value));
                } else {
                    let targets: Vec<&Expr> = a.targets.iter().collect();
                    self.emit_global(stmt, at, &targets, Some(&a.value));
                }
                self.emit_chained(&a.targets, at);
                for t in &a.targets {
                    self.child(Frame::Terminal("assign-target"), t, at);
                }
                self.child(Frame::AssignValue(&a.targets), &a.value, at);
            }
            Stmt::AnnAssign(a) => {
                let global = matches!(&*a.target,
                    Expr::Name(name) if self.class_globals(at.scope).contains(name.id.as_str()));
                if global {
                    self.emit_global(stmt, at, &[&*a.target], a.value.as_deref());
                } else if self.emits_assign(at.scope) {
                    let t = vec![self.value(Some(&a.target), false)];
                    let ann = self.value(Some(&a.annotation), true);
                    let v = self.enc.assigned(a.value.as_deref(), self.src);
                    self.emit_assign(stmt, at, ":".to_string(), t, Some(ann), v);
                } else if a.value.is_some() {
                    self.emit_global(stmt, at, &[&*a.target], a.value.as_deref());
                }
                self.child(Frame::Terminal("annassign-target"), &a.target, at);
                self.child(Frame::Terminal("annotation"), &a.annotation, at);
                let value = a.value.as_deref();
                self.opt_child(Frame::AnnAssignValue(&a.target), value, at);
            }
            Stmt::AugAssign(a) => {
                let op = binop(a.op);
                let global = matches!(&*a.target,
                    Expr::Name(name) if self.class_globals(at.scope).contains(name.id.as_str()));
                if global {
                    self.emit_global(stmt, at, &[&*a.target], Some(&a.value));
                } else if self.emits_assign(at.scope) {
                    let t = vec![self.value(Some(&a.target), false)];
                    let v = self.enc.assigned(Some(&a.value), self.src);
                    self.emit_assign(stmt, at, format!("{op}="), t, None, v);
                } else {
                    self.emit_global(stmt, at, &[&*a.target], Some(&a.value));
                }
                self.class_change(stmt, a, at);
                self.emit_modules_or(a, at);
                self.emit_augment(a, at);
                self.child(Frame::Terminal("augassign-target"), &a.target, at);
                self.child(Frame::AugAssignValue(op, &a.target), &a.value, at);
            }
            Stmt::TypeAlias(a) => {
                if self.emits_assign(at.scope) {
                    let t = vec![self.value(Some(&a.name), false)];
                    let v = self.value(Some(&a.value), true);
                    self.emit_assign(stmt, at, "type".to_string(), t, None, v);
                }
                self.child(Frame::Terminal("typealias-target"), &a.name, at);
                if let Some(tp) = &a.type_params {
                    self.type_params(tp, at);
                }
                self.child(Frame::TypeAliasValue(name_id(&a.name)), &a.value, at);
            }
            Stmt::Expr(e) => {
                self.emit_mutation(stmt, &e.value, at);
                self.statement = (at.scope == -1).then_some(&*e.value);
                self.child(Frame::Terminal("expr"), &e.value, at);
                self.statement = None;
            }
            Stmt::Global(g) => {
                let names = self.globals.entry(at.scope).or_default();
                names.extend(g.names.iter().map(ToString::to_string));
            }
            Stmt::Return(r) => self.opt_child(Frame::Terminal("return"), r.value.as_deref(), at),
            Stmt::Delete(d) => {
                for t in &d.targets {
                    self.child(Frame::Terminal("del"), t, at);
                }
            }
            Stmt::If(i) => {
                self.visit_if(&i.test, &i.body, i.range.start(), &i.elif_else_clauses, at);
            }
            Stmt::For(f) => {
                self.child(Frame::Terminal("for-target"), &f.target, at);
                self.for_stmt = Some(f);
                self.child(Frame::Terminal("for-iter"), &f.iter, at);
                self.for_stmt = None;
                let bound = self.loop_values(f, at);
                let pushed = bound.is_some();
                self.loops.extend(bound);
                let elements = self.elements.len();
                self.loop_elements(&f.target, &f.iter, at.scope, &f.body);
                self.body(&f.body, Self::inner(at, BLOCK));
                self.elements.truncate(elements);
                if pushed {
                    self.loops.pop();
                }
                self.body(&f.orelse, Self::inner(at, BLOCK));
            }
            Stmt::While(w) => {
                self.child(Frame::Terminal("while-test"), &w.test, at);
                self.body(&w.body, Self::inner(at, BLOCK));
                self.body(&w.orelse, Self::inner(at, BLOCK));
            }
            Stmt::With(w) => {
                for item in &w.items {
                    self.child(Frame::Terminal("with"), &item.context_expr, at);
                    let target = item.optional_vars.as_deref();
                    self.opt_child(Frame::Terminal("with-target"), target, at);
                }
                self.body(&w.body, Self::inner(at, BLOCK));
            }
            Stmt::Try(t) => {
                let inner = Self::inner(at, TRY);
                self.body(&t.body, inner);
                for handler in &t.handlers {
                    let ast::ExceptHandler::ExceptHandler(handler) = handler;
                    self.opt_child(Frame::Terminal("except"), handler.type_.as_deref(), inner);
                    if let Some(name) = &handler.name {
                        let pos = self.lines.pos(name.range.start());
                        self.emit_rebinding(name.as_str(), pos, inner, false);
                    }
                    self.body(&handler.body, inner);
                }
                self.body(&t.orelse, inner);
                self.body(&t.finalbody, inner);
            }
            Stmt::Match(m) => {
                self.child(Frame::Terminal("match"), &m.subject, at);
                let case_at = Self::inner(at, BLOCK);
                for case in &m.cases {
                    self.pattern(&case.pattern, case_at);
                    let guard = case.guard.as_deref();
                    self.opt_child(Frame::Terminal("case-guard"), guard, case_at);
                    self.body(&case.body, case_at);
                }
            }
            Stmt::Raise(r) => {
                self.opt_child(Frame::Terminal("raise"), r.exc.as_deref(), at);
                self.opt_child(Frame::Terminal("raise-from"), r.cause.as_deref(), at);
            }
            Stmt::Assert(a) => {
                self.child(Frame::Terminal("assert"), &a.test, at);
                self.opt_child(Frame::Terminal("assert-msg"), a.msg.as_deref(), at);
            }
            _ => {}
        }
    }

    /// The audit (round 10): `W += X` iterates X and `W |= X` hashes and compares the items. X
    /// must be a display, a literal or a builtin-typed value, whose iteration runs no code (an
    /// instance's `__iter__` may yield anything); else W escapes. `|=` needs every item proved
    /// (`?$`). Module-level and class-body statements on a name only; T11 and the class-body
    /// change read the rest.
    fn emit_augment(&mut self, a: &'a ast::StmtAugAssign, at: At) {
        if !self.wants(Kind::Escapes) || !self.emits_assign(at.scope) {
            return;
        }
        let Expr::Name(target) = &*a.target else {
            return;
        };
        if !matches!(a.op, ast::Operator::Add | ast::Operator::BitOr) {
            return;
        }
        let iterated = matches!(
            &*a.value,
            Expr::List(_) | Expr::Tuple(_) | Expr::Set(_) | Expr::Dict(_)
        ) || plain_literal(&a.value)
            || self.kind_of(&a.value, at.scope, &[]).exact;
        if !iterated {
            self.emit_escape(target, at, target.id.as_str());
        } else if matches!(a.op, ast::Operator::BitOr) {
            self.emit_escape(target, at, &format!("{}?$", target.id));
        }
    }

    /// An augmented assignment in a class body to a name the body has not definitely bound
    /// before (`shadowed`) reads the module's value and changes it in place (`list.__iadd__`):
    /// a change of the module's name, at every such statement of the body. T11's form (`+=` or
    /// `|=` of a display or a literal, on a builtin-typed name) writes the module's change row;
    /// any other is an escape of the module's name.
    fn class_change(&mut self, stmt: &'a Stmt, a: &'a ast::StmtAugAssign, at: At) {
        if !self.wants(Kind::Escapes) || !self.defs.is_class(at.scope) {
            return;
        }
        let Expr::Name(target) = &*a.target else {
            return;
        };
        let id = target.id.as_str();
        if self.bound.contains_key(id) || self.shadowed(at.scope, id, stmt.range().start()) {
            return;
        }
        let module_builtin = (self.identities.get(&(-1, id)))
            .is_some_and(|shape| shape.exact && shape.relies.is_empty());
        let operand = builtin_literal(&a.value);
        let keeps = matches!(a.op, ast::Operator::Add | ast::Operator::BitOr);
        let flags = self.out.def_flags[at.scope as usize];
        let module = At {
            scope: -1,
            header: -1,
            flags,
            main_block: at.main_block,
        };
        if !(keeps && module_builtin && operand && self.wants(Kind::Assigns)) {
            let pos = self.lines.pos(target.range.start());
            self.out.escapes.push(Tag {
                site: module.site(pos),
                name: id.to_string(),
            });
            return;
        }
        let t = vec![self.value(Some(&a.target), false)];
        let v = self.enc.assigned(Some(&a.value), self.src);
        self.emit_assign(stmt, module, format!("{}=", binop(a.op)), t, None, v);
    }

    /// Whether the body of class `class`, before `site`, definitely binds `id` itself: its last
    /// top-level statement that binds or unbinds `id` (in any block of it) is a plain
    /// `id = <display or literal>` that reads no `id`. An annotation, `del`, `for`, `except ...
    /// as`, `match`, a walrus or `id = id` does not shadow the module's name.
    fn shadowed(&self, class: i64, id: &str, site: TextSize) -> bool {
        let DefNode::Class(class) = self.defs.entries[class as usize].node else {
            return false;
        };
        let mut shadowed = false;
        for stmt in class
            .body
            .iter()
            .take_while(|stmt| stmt.range().end() <= site)
        {
            let plain = match stmt {
                Stmt::Assign(a) => {
                    a.targets
                        .iter()
                        .any(|t| matches!(t, Expr::Name(n) if n.id.as_str() == id))
                        && builtin_literal(&a.value)
                        && !reads_name(&a.value, id)
                }
                _ => false,
            };
            if plain {
                shadowed = true;
            } else if binds_anywhere(stmt, id) {
                shadowed = false;
            }
        }
        shadowed
    }

    /// A `def` or `class` binds its name, decorated or not: a rebinding when the file also
    /// assigns the name somewhere (`emit_rebinding`).
    fn definition(&mut self, name: &ast::Identifier, at: At) {
        let id = name.as_str();
        let global = (self.globals.get(&at.scope)).is_some_and(|names| names.contains(id));
        if self.stored.contains(id) || self.bound.contains_key(id) || global {
            let pos = self.lines.pos(name.range.start());
            self.emit_rebinding(name.as_str(), pos, at, false);
        }
    }

    fn pattern(&mut self, pattern: &'a Pattern, at: At) {
        match pattern {
            Pattern::MatchValue(p) => self.child(Frame::Terminal("case"), &p.value, at),
            Pattern::MatchSequence(p) => {
                for sub in &p.patterns {
                    self.pattern(sub, at);
                }
            }
            Pattern::MatchMapping(p) => {
                self.capture(p.rest.as_ref(), at);
                for key in &p.keys {
                    self.child(Frame::Terminal("case"), key, at);
                }
                for sub in &p.patterns {
                    self.pattern(sub, at);
                }
            }
            Pattern::MatchClass(p) => {
                self.child(Frame::Terminal("case"), &p.cls, at);
                for sub in &p.arguments.patterns {
                    self.pattern(sub, at);
                }
                for kw in &p.arguments.keywords {
                    self.pattern(&kw.pattern, at);
                }
            }
            Pattern::MatchAs(p) => {
                self.capture(p.name.as_ref(), at);
                if let Some(sub) = &p.pattern {
                    self.pattern(sub, at);
                }
            }
            Pattern::MatchOr(p) => {
                for sub in &p.patterns {
                    self.pattern(sub, at);
                }
            }
            Pattern::MatchStar(p) => self.capture(p.name.as_ref(), at),
            Pattern::MatchSingleton(_) => {}
        }
    }

    /// A name a capture pattern binds (`case W:`, `*rest`, `**rest`).
    fn capture(&mut self, name: Option<&ast::Identifier>, at: At) {
        if let Some(name) = name {
            let pos = self.lines.pos(name.range.start());
            self.emit_rebinding(name.as_str(), pos, at, false);
        }
    }

    fn type_params(&mut self, tp: &'a ast::TypeParams, at: At) {
        let step = Frame::Terminal("typeparam");
        for param in &tp.type_params {
            match param {
                ast::TypeParam::TypeVar(t) => {
                    self.opt_child(step, t.bound.as_deref(), at);
                    self.opt_child(step, t.default.as_deref(), at);
                }
                ast::TypeParam::ParamSpec(t) => self.opt_child(step, t.default.as_deref(), at),
                ast::TypeParam::TypeVarTuple(t) => self.opt_child(step, t.default.as_deref(), at),
            }
        }
    }

    /// An `if` and its `elif` chain read as `CPython`'s nested `If` in `orelse`.
    fn visit_if(
        &mut self,
        test: &'a Expr,
        body: &'a [Stmt],
        start: TextSize,
        rest: &'a [ast::ElifElseClause],
        at: At,
    ) {
        if let Expr::Compare(cmp) = test
            && cmp.operands[0].is_name_expr()
            && self.wants(Kind::Branches)
        {
            let (l, c) = self.lines.pos(start);
            let last = body.last().map_or(start, |s| s.range().end());
            let test_value = self.value(Some(test), false);
            self.out.branches.push(Branch {
                site: at.site((l, c)),
                body_end: self.lines.line(last),
                test: test_value,
            });
        }
        self.child(Frame::Terminal("if-test"), test, at);
        let type_checking = is_type_checking_test(test);
        let mut body_at = Self::inner(at, if type_checking { TYPE_ONLY } else { IF });
        body_at.main_block |= is_main_test(test) && !self.binds_main_name();
        self.body(body, body_at);
        let else_at = Self::inner(at, if type_checking { TC_ELSE } else { IF });
        let Some(first) = rest.first() else {
            return;
        };
        match &first.test {
            Some(t) => self.visit_if(t, &first.body, first.range.start(), &rest[1..], else_at),
            None => self.body(&first.body, else_at),
        }
    }

    /// Whether the file binds `__name__` itself, in any scope and by any form, or has code that may
    /// (`NamespaceWriters::sets_main_name`): a test of it then says nothing about how the file runs.
    fn binds_main_name(&self) -> bool {
        self.binds_name("__name__")
            || self.bound.contains_key("__name__")
            || self.parameters.contains("__name__")
            || self.sets_main_name
    }

    /// Decorators, bases, class keywords, annotations, defaults and type params belong to the
    /// enclosing scope; the def is their header.
    fn visit_def(&mut self, node: DefNode<'a>, at: At) {
        let idx = self.defs.idx(node);
        self.out.def_flags[idx] = at.flags;
        let header = At {
            header: idx as i64,
            ..at
        };
        for d in node.decorators() {
            self.child(Frame::Terminal("decorator"), &d.expression, header);
        }
        if let Some(tp) = node.type_params() {
            self.type_params(tp, header);
        }
        let flag = match node {
            DefNode::Func(f) => {
                for param in &f.parameters {
                    let name = param.name().as_str();
                    self.opt_child(Frame::ParamAnn(name), param.annotation(), header);
                    self.opt_child(Frame::ParamDefault(name), param.default(), header);
                }
                self.opt_child(Frame::Terminal("returns"), f.returns.as_deref(), header);
                FUNC
            }
            DefNode::Class(c) => {
                if let Some(args) = &c.arguments {
                    for (i, base) in args.args.iter().enumerate() {
                        self.child(Frame::Base(i), base, header);
                    }
                    for kw in &args.keywords {
                        let name = kw.arg.as_ref().map(ruff_python_ast::Identifier::as_str);
                        self.child(Frame::ClassKw(name), &kw.value, header);
                    }
                }
                CLASS
            }
        };
        let body_at = At {
            scope: idx as i64,
            header: -1,
            flags: at.flags | flag,
            main_block: at.main_block,
        };
        self.body(node.body(), body_at);
    }

    fn push_import(
        &mut self,
        alias: &ast::Alias,
        at: At,
        module: Option<&str>,
        level: u32,
        name: Option<&str>,
    ) {
        let (l, c) = self.lines.pos(alias.range.start());
        // An import in a class body or a function that declares the name `global` binds the
        // module's name.
        if at.scope != -1 && name != Some("*") {
            let full = alias.name.as_str();
            let bound = match &alias.asname {
                Some(asname) => asname.as_str(),
                None if name.is_some() => full,
                None => full.split('.').next().unwrap_or(full),
            };
            self.emit_rebinding(bound, (l, c), at, false);
        }
        if !self.wants(Kind::Imports) {
            return;
        }
        self.out.imports.push(Import {
            scope: at.scope,
            l,
            c,
            flags: at.flags,
            module: module.map(str::to_string),
            level,
            name: name.map(str::to_string),
            asname: alias.asname.as_ref().map(ToString::to_string),
        });
    }

    fn emit_assign(
        &mut self,
        stmt: &Stmt,
        at: At,
        op: String,
        t: Vec<Value>,
        ann: Option<Value>,
        v: Value,
    ) {
        let (l, c) = self.lines.pos(stmt.range().start());
        self.out.assigns.push(Assign {
            ann,
            c,
            f: at.flags,
            l,
            op,
            s: at.scope,
            t,
            v,
        });
    }

    /// A module-level call that changes an import-bound name in place (`from x import W` then
    /// `W.append(B)`), as an assignment row: op `()`, the target `name.method`, the call as the
    /// value (limit 1: it is read as its own module binds it). A name this module binds is the use
    /// table's (T11, `emit_change`).
    fn emit_mutation(&mut self, stmt: &Stmt, value: &Expr, at: At) {
        if at.scope != -1 || !self.emits_assign(at.scope) {
            return;
        }
        let Expr::Call(call) = value else {
            return;
        };
        let Expr::Attribute(method) = call.func.as_ref() else {
            return;
        };
        let Expr::Name(name) = method.value.as_ref() else {
            return;
        };
        if !MUTATORS.contains(&method.attr.as_str()) || !self.bound.contains_key(name.id.as_str()) {
            return;
        }
        let target = Value::Chain(format!("{}.{}", name.id, method.attr));
        let v = self.enc.assigned(Some(value), self.src);
        self.emit_assign(stmt, at, "()".to_string(), vec![target], None, v);
    }

    /// An assignment in a function to a name the function declares `global`: a module-level row
    /// with op `global`, the statement's flags and the assigned value, so the reading knows what
    /// the function may bind the name to.
    fn emit_global(&mut self, stmt: &Stmt, at: At, targets: &[&Expr], value: Option<&Expr>) {
        if at.scope == -1 || !self.wants(Kind::Assigns) || targets.is_empty() {
            return;
        }
        let class = self.class_globals(at.scope);
        let declared = |name: &str| {
            class.contains(name)
                || (!self.defs.is_class(at.scope)
                    && self
                        .globals
                        .get(&at.scope)
                        .is_some_and(|n| n.contains(name)))
        };
        let bound: Vec<String> = targets
            .iter()
            .filter_map(|target| match target {
                Expr::Name(name) if declared(name.id.as_str()) => Some(name.id.to_string()),
                _ => None,
            })
            .collect();
        if bound.is_empty() {
            return;
        }
        let v = self.enc.assigned(value, self.src);
        let module = At { scope: -1, ..at };
        for name in bound {
            let target = Value::Chain(name);
            self.emit_assign(
                stmt,
                module,
                "global".to_string(),
                vec![target],
                None,
                v.clone(),
            );
        }
    }

    /// The names a class body (`scope`) declares `global` (round 11, family 11): they bind at
    /// module level, as a function's do. Empty for any other scope.
    fn class_globals(&self, scope: i64) -> HashSet<&'a str> {
        if scope < 0 || !self.defs.is_class(scope) {
            return HashSet::new();
        }
        match self.defs.entries[scope as usize].node {
            DefNode::Class(class) => declared_global(&class.body),
            DefNode::Func(_) => HashSet::new(),
        }
    }

    /// A chained assignment (`W = _V = [A]`) binds every target to the same object: each name
    /// target is an alias of every other (`W~_V`, `_V~W`), so a change, a use or an escape
    /// through any of them is one of each. A target that is not a plain name (an attribute, a
    /// subscript, an unpacking) hands the object on: every name target escapes.
    fn emit_chained(&mut self, targets: &'a [Expr], at: At) {
        if targets.len() < 2 || !self.wants(Kind::Escapes) || !self.emits_assign(at.scope) {
            return;
        }
        let names: Vec<&'a ast::ExprName> = targets.iter().filter_map(Expr::as_name_expr).collect();
        let plain = names.len() == targets.len();
        for name in &names {
            let others: Vec<&str> = (names.iter())
                .filter(|other| other.id != name.id)
                .map(|other| other.id.as_str())
                .collect();
            let row = if !plain {
                name.id.to_string()
            } else if others.is_empty() {
                continue;
            } else {
                format!("{}~{}", name.id, others.join(","))
            };
            self.emit_escape(name, at, &row);
        }
    }

    /// A use of a module-level name in a function body, in the value bound to a name the
    /// function declares `global` (`global _X; _X = W`): the module's `_X` may be W itself
    /// (`W~_X`) or hold it (`W^_X`), so every module-level change, use and escape of `_X` is one
    /// of W.
    fn emit_global_alias(&mut self, name: &'a ast::ExprName, at: At) {
        if at.scope == -1 || self.emits_assign(at.scope) || !self.wants(Kind::Escapes) {
            return;
        }
        let id = name.id.as_str();
        let Some(declared) = self.globals.get(&at.scope) else {
            return;
        };
        let module = declared.contains(id) || !self.binds_locally(at.scope, id);
        if !module || !self.identities.contains_key(&(-1, id)) || self.bound.contains_key(id) {
            return;
        }
        let Some(index) = (self.path.iter()).rposition(|frame| {
            matches!(
                frame,
                Frame::AssignValue(_)
                    | Frame::AnnAssignValue(_)
                    | Frame::AugAssignValue(..)
                    | Frame::Walrus(_)
            )
        }) else {
            return;
        };
        let targets: Vec<&str> = match self.path[index] {
            Frame::AssignValue(targets) => {
                let mut names = Vec::new();
                for target in targets {
                    target_names(target, &mut names);
                }
                names
            }
            Frame::AnnAssignValue(target) | Frame::AugAssignValue(_, target) => {
                let mut names = Vec::new();
                target_names(target, &mut names);
                names
            }
            Frame::Walrus(target) => vec![target],
            _ => Vec::new(),
        };
        let globals: Vec<&str> = (targets.into_iter())
            .filter(|target| declared.contains(*target) && *target != id)
            .collect();
        if globals.is_empty() {
            return;
        }
        let whole = index + 1 == self.path.len()
            && matches!(
                self.path[index],
                Frame::AssignValue(_) | Frame::AnnAssignValue(_)
            );
        let link = if whole { '~' } else { '^' };
        let row = format!("{id}{link}{}", globals.join(","));
        self.emit_escape(name, At { scope: -1, ..at }, &row);
    }

    /// An `escapes` row: a name the item reading cannot read at the name node's site.
    fn emit_escape(&mut self, name: &ast::ExprName, at: At, escaped: &str) {
        let (l, c) = self.lines.pos(name.range.start());
        self.out.escapes.push(Tag {
            site: at.site((l, c)),
            name: escaped.to_string(),
        });
    }

    /// An `escapes` row of `*` at `pos`: code that reaches every name of the module, so any of
    /// them may be changed or bound again.
    fn emit_everything(&mut self, pos: (i64, i64)) {
        if !self.wants(Kind::Escapes) {
            return;
        }
        let module = At {
            scope: -1,
            header: -1,
            flags: 0,
            main_block: false,
        };
        self.out.escapes.push(Tag {
            site: module.site(pos),
            name: "*".to_string(),
        });
    }

    /// A use of a module-level or class-body name (or a comprehension's variable over one) in a
    /// module-level or class-body expression: the use reading. The inventory says what the name
    /// is (`start`); the use table reads the name's own value (`read_value`): read, bound as an
    /// alias (`name~TARGETS`) or into a record (`name>TARGETS@CALLEES`), changed in place by a
    /// statement whose mutation row the table writes, or escaped (`name`; `name.*` for a class,
    /// or when handed to `setattr` or `delattr`). Where the value, or what the use takes out of
    /// it, goes then (`carry`, `consume`) decides for its sources: when it escapes, each source
    /// escapes, so an escape lands on every root list. A use in an `if TYPE_CHECKING:` branch
    /// never runs, so it is none.
    #[expect(
        clippy::too_many_lines,
        reason = "one ordered pass whose steps share local state; a split is a redesign"
    )]
    fn emit_use(&mut self, name: &'a ast::ExprName, at: At) {
        if !self.wants(Kind::Escapes) {
            return;
        }
        let id = name.id.as_str();
        let pos = self.lines.pos(name.range.start());
        if name.ctx != ExprContext::Load {
            let (_, up) = climb(&self.path);
            let steps: Vec<&str> = up.split(' ').collect();
            if steps.contains(&"comp:target") {
                return;
            }
            let assignment = steps.iter().any(|step| {
                matches!(
                    *step,
                    "assign-target" | "annassign-target" | "augassign-target" | "typealias-target"
                )
            });
            self.emit_rebinding(id, pos, at, assignment);
            return;
        }
        if at.flags & TYPE_ONLY == 0 {
            self.emit_global_alias(name, at);
        }
        if at.flags & TYPE_ONLY != 0 || !self.emits_assign(at.scope) || self.bound.contains_key(id)
        {
            return;
        }
        let Some((reached, used, start)) = self.start(id, at) else {
            return;
        };
        let frames = &self.path[..self.path.len() - used];
        let handed = matches!(frames.last(), Some(Frame::Arg(call, 0))
            if matches!(callee_text(call).as_str(), "setattr" | "delattr"));
        let site = name.range.start();
        self.relied.borrow_mut().clear();
        if let Start::Value(shape) | Start::Variable(shape) = &start
            && shape.exact
        {
            let relies = shape.relies.iter().map(|class| format!("#{class}"));
            self.relied.borrow_mut().extend(relies);
        }
        let outcome = match &start {
            _ if handed => Outcome::Escape,
            Start::Value(shape) => {
                self.read_value(frames, shape.exact, at, !reached.contains('.'), site)
            }
            Start::Variable(_) => Outcome::Read,
            Start::Class => self.read_holder(frames, false, at),
            Start::Record => self.read_holder(frames, true, at),
            Start::Inherited(_) => Outcome::Escape,
        };
        if let Start::Value(shape) | Start::Variable(shape) = &start {
            // The sources: with no step kept, the value goes where its own reading says (an
            // item where `consume` says); else what the steps made goes where `consume` says.
            let escapes = match self.carry(used, shape, at) {
                None if handed => true,
                None if shape.item => !self.consume(frames, shape, site, at.scope),
                None => matches!(outcome, Outcome::Escape),
                Some((top, kept)) => !self.consume(&self.path[..top], &kept, site, at.scope),
            };
            if escapes {
                for (source, scope) in &shape.sources {
                    self.emit_escape(
                        name,
                        At {
                            scope: *scope,
                            ..at
                        },
                        source,
                    );
                }
            }
        }
        let mut relied = std::mem::take(&mut *self.relied.borrow_mut());
        // `$` (family 7): the read runs code of the items it compares, hashes, formats or
        // releases. Each source's items must be proved inert: a `?$` row where it lives.
        if let Some(at_items) = relied.iter().position(|dep| dep == "$") {
            relied.swap_remove(at_items);
            relied.retain(|dep| dep != "$");
            let sources = match &start {
                Start::Value(shape) | Start::Variable(shape) => shape.sources.clone(),
                _ => vec![(reached.clone(), at.scope)],
            };
            if !matches!(outcome, Outcome::Escape) {
                // A copy of a source holds the values it gained too (round 11, family 9): when
                // the value used is a container, not an item, each other source's read needs the
                // used name's items proved (`$NAME`), which hold its sources' and its own.
                let copy =
                    matches!(&start, Start::Value(shape) | Start::Variable(shape) if !shape.item);
                for (source, scope) in &sources {
                    let extra = if copy && *source != reached {
                        format!(",${reached}")
                    } else {
                        String::new()
                    };
                    let site = At {
                        scope: *scope,
                        ..at
                    };
                    self.emit_escape(name, site, &format!("{source}?${extra}"));
                }
            }
        }
        if !matches!(outcome, Outcome::Escape) && !relied.is_empty() {
            relied.sort();
            relied.dedup();
            self.emit_escape(name, at, &format!("{reached}?{}", relied.join(",")));
        }
        let row = match outcome {
            Outcome::Read => return,
            Outcome::Changed(call) => return self.emit_change(call, &reached, at),
            Outcome::Alias(targets) => {
                // A class body's `global` target is the module's name (family 11).
                let declared = self.class_globals(at.scope);
                let (globals, own): (Vec<&str>, Vec<&str>) = targets
                    .split(',')
                    .partition(|target| declared.contains(target));
                if !globals.is_empty() {
                    let module = At { scope: -1, ..at };
                    self.emit_escape(name, module, &format!("{reached}~{}", globals.join(",")));
                }
                if own.is_empty() {
                    return;
                }
                format!("{reached}~{}", own.join(","))
            }
            Outcome::Record(targets, callees) => {
                format!("{reached}>{targets}@{}", callees.join(","))
            }
            Outcome::Escape => match start {
                Start::Variable(_) => return,
                Start::Inherited(class) => {
                    for held in self.lineage_names(class) {
                        self.emit_escape(name, At { scope: -1, ..at }, &format!("{held}.*"));
                    }
                    return;
                }
                Start::Class => format!("{reached}.*"),
                _ if handed => format!("{reached}.*"),
                _ => reached,
            },
        };
        // A class's attributes are keys of the module (`Class.ATTR`), whichever scope uses it.
        let at = if row.ends_with(".*") {
            At { scope: -1, ..at }
        } else {
            at
        };
        self.emit_escape(name, at, &row);
    }

    /// Climbs the expressions around a use (`stack`; the use is `used` attribute steps above
    /// the name) while each keeps what it reads (`step`). None when the first keeps nothing of
    /// it; else the length of `path` at the last expression that keeps it, and its kind there.
    fn carry(&self, used: usize, shape: &Shape, at: At) -> Option<(usize, Shape)> {
        let mut index = self.stack.len().checked_sub(1 + used)?;
        let mut kind = shape.clone();
        let mut kept = false;
        while index > 0 {
            let (child, _) = self.stack[index];
            let (parent, _) = self.stack[index - 1];
            let Some(step) = self.step(parent, child, &kind, at.scope, &self.items) else {
                break;
            };
            kind = step;
            index -= 1;
            kept = true;
        }
        kept.then(|| (self.stack[index].1, kind))
    }

    /// Whether the place a value reaches (its frames, innermost last) keeps all of its sources
    /// in: names bound to it (the inventory gives them its kind), a statement that drops it, a
    /// test, formatting or a comparison with literals of an item or a builtin-typed value (an
    /// item's own dunders receive the item only), `is`, iteration of a builtin-typed value (its
    /// targets are items: `comprehension_items`, the inventory), and a store into one or a
    /// reading or changing method of one with no keyword. Anything else hands it on: each
    /// source escapes. `site` tells the use's own operand from the others.
    fn consume(&self, frames: &[Frame<'a>], kind: &Shape, site: TextSize, scope: i64) -> bool {
        if kind.part != Part::Whole {
            return false;
        }
        let up = |k: usize| frames.len().checked_sub(k).map(|i| frames[i]);
        let Some(first) = up(1) else {
            return true;
        };
        let reads = kind.exact || kind.item;
        // Family 7: a test of an item runs its `__bool__`; formatting, a comparison and a
        // changing or reading method run its items' code (`needs_items`).
        let items = |kept: bool| {
            if kept {
                self.needs_items();
            }
            kept
        };
        match first {
            Frame::Terminal("expr") => true,
            Frame::Terminal("if-test" | "while-test" | "assert")
            | Frame::Step("ifexp:test" | "comp:if")
            | Frame::Op("unary:", "not") => {
                if kind.item {
                    self.needs_items();
                }
                reads
            }
            Frame::Step("fstr") => items(reads && self.fstring_inert(site, scope)),
            // Unpacking each item into a target that is no plain name runs the item's
            // `__iter__` (round 11, the audit): the item proof.
            Frame::Terminal("for-iter") | Frame::Step("comp:iter") => {
                if kind.exact && self.unpacks_items(first) {
                    self.needs_items();
                }
                kind.exact
            }
            Frame::AssignValue(targets) => targets.iter().all(Expr::is_name_expr),
            Frame::AnnAssignValue(target) => target.is_name_expr(),
            Frame::Arg(call, _) | Frame::Kw(call, Some(_)) => {
                let others = (call.arguments.args.iter())
                    .chain(call.arguments.keywords.iter().map(|keyword| &keyword.value))
                    .filter(|value| !value.range().contains(site))
                    .all(|value| self.formatted_inert(value, scope));
                items(reads && !has_star_arguments(call) && is_format_call(call) && others)
            }
            Frame::Operand("cmp:", _, Expr::Compare(compare)) => {
                let identity =
                    (compare.ops.iter()).all(|op| matches!(op, ast::CmpOp::Is | ast::CmpOp::IsNot));
                let plain = compare.ops.iter().all(|op| {
                    matches!(
                        op,
                        ast::CmpOp::Eq
                            | ast::CmpOp::NotEq
                            | ast::CmpOp::In
                            | ast::CmpOp::NotIn
                            | ast::CmpOp::Is
                            | ast::CmpOp::IsNot
                    )
                });
                let others = (compare.operands.iter()).filter(|o| !o.range().contains(site));
                identity || items(reads && plain && others.into_iter().all(plain_literal))
            }
            Frame::Operand("bin:", "%", Expr::BinOp(binary)) => items(
                kind.exact
                    && binary.left.is_string_literal_expr()
                    && binary.right.range().contains(site),
            ),
            Frame::SubValue(subscript) => {
                items(kind.exact && !subscript.ctx.is_load() && index_literal(&subscript.slice))
            }
            Frame::Attr(method) => {
                let Some(Frame::CallFunc(call)) = up(2) else {
                    return false;
                };
                let arguments = &call.arguments.args;
                let literal = arguments.iter().all(plain_literal);
                let simple =
                    kind.exact && !has_star_arguments(call) && call.arguments.keywords.is_empty();
                match method {
                    "append" | "extend" | "reverse" => simple,
                    "insert" => simple && arguments.first().is_some_and(index_literal),
                    "count" | "index" | "remove" | "discard" | "clear" | "sort" | "add"
                    | "update" => items(simple && literal),
                    _ => false,
                }
            }
            _ => false,
        }
    }

    /// Whether the loop whose iterable is being walked (a `for` statement's, or a
    /// comprehension's, `frame`) unpacks each item: its target is no plain name.
    fn unpacks_items(&self, frame: Frame<'a>) -> bool {
        let target = match frame {
            Frame::Terminal("for-iter") => self.for_stmt.map(|f| &*f.target),
            _ => (self.stack.iter().rev()).find_map(|(expr, _)| {
                let generators: &'a [ast::Comprehension] = match expr {
                    Expr::ListComp(c) => &c.generators,
                    Expr::SetComp(c) => &c.generators,
                    Expr::DictComp(c) => &c.generators,
                    Expr::Generator(c) => &c.generators,
                    _ => return None,
                };
                let site = self.stack.last()?.0.range();
                (generators.iter())
                    .find(|g| g.iter.range().contains_range(site))
                    .map(|g| &g.target)
            }),
        };
        target.is_none_or(|target| !target.is_name_expr())
    }

    /// What a use of `id` starts as, the name it reaches (`Reg.WORKFLOWS` through a class's
    /// attributes) and how many parent frames that takes: a comprehension's variable, a class
    /// this file defines, a record, a class attribute or a name as the inventory says
    /// (`attribute_kind`, `name_kind`), or an attribute the class body does not bind (it may be a
    /// base's). None for a name the file does not bind at module level or in a class body, and
    /// for a comprehension variable of no source: no name the link reads.
    fn start(&self, id: &'a str, at: At) -> Option<(String, usize, Start)> {
        if let Some((_, shape)) = self
            .items
            .iter()
            .rev()
            .find(|(variable, _)| *variable == id)
        {
            if shape.sources.is_empty() {
                return None;
            }
            return Some((id.to_string(), 0, Start::Variable(shape.clone())));
        }
        let (reached, used, chain) = self.class_attribute(id);
        let start = match chain {
            Chain::Class => Start::Class,
            Chain::Attribute(class, attribute) => match self.identities.get(&(class, attribute)) {
                Some(shape) if shape.record => Start::Record,
                Some(_) => Start::Value(self.attribute_kind(class, attribute)),
                None => Start::Inherited(class),
            },
            Chain::Name => {
                if self.shape_of(at.scope, id)?.record {
                    Start::Record
                } else {
                    Start::Value(self.name_kind(id, at.scope, &[]))
                }
            }
        };
        Some((reached, used, start))
    }

    /// Where a use of a name reaches through the attributes of a class this file defines
    /// (`Reg.WORKFLOWS`, `Outer.Inner.ATTR`, `getattr(Reg, "WORKFLOWS")`), and how many parent
    /// frames that takes. An instance (`Reg()`) is a use of the class.
    fn class_attribute(&self, id: &'a str) -> (String, usize, Chain<'a>) {
        let path = &self.path;
        let Some(mut class) = self.class_in(-1, id) else {
            return (id.to_string(), 0, Chain::Name);
        };
        let mut name = id.to_string();
        let mut used = 0;
        loop {
            let at = path.len() - used;
            let Some(attribute) = at.checked_sub(1).and_then(|i| attribute_of(path[i])) else {
                return (name, used, Chain::Class);
            };
            name = format!("{name}.{attribute}");
            used = path.len() - (at - 1);
            match self.class_in(class, attribute) {
                Some(inner) => class = inner,
                None => return (name, used, Chain::Attribute(class, attribute)),
            }
        }
    }

    /// A class this file defines and the classes of this file it inherits from, by dotted name
    /// (`Inherited`): an attribute its body does not bind may be any of theirs.
    fn lineage_names(&self, class: i64) -> Vec<String> {
        let mut out = Vec::new();
        let mut stack = vec![class];
        while let Some(class) = stack.pop() {
            let name = self.class_path(class);
            if out.contains(&name) {
                continue;
            }
            out.push(name);
            let DefNode::Class(node) = self.defs.entries[class as usize].node else {
                continue;
            };
            let bases = node.arguments.iter().flat_map(|a| a.args.iter());
            for base in bases {
                let found = match base {
                    Expr::Name(name) => self.class_in(-1, name.id.as_str()),
                    Expr::Attribute(_) => (self.class_chain(base))
                        .and_then(|(parent, name)| self.class_in(parent, name)),
                    _ => None,
                };
                stack.extend(found);
            }
        }
        out
    }

    /// A mutation row for a change T11 accepts (`W.append(B)` as a module-level statement): an
    /// assignment row with op `()`, the target `name.method`, the call as the value.
    fn emit_change(&mut self, call: &'a ast::ExprCall, reached: &str, at: At) {
        let Some(value) = self.statement else {
            return;
        };
        let Expr::Attribute(method) = call.func.as_ref() else {
            return;
        };
        let target = Value::Chain(format!("{reached}.{}", method.attr));
        let (l, c) = self.lines.pos(value.range().start());
        let v = self.enc.assigned(Some(value), self.src);
        self.out.assigns.push(Assign {
            ann: None,
            c,
            f: at.flags,
            l,
            op: "()".to_string(),
            s: at.scope,
            t: vec![target],
            v,
        });
    }

    /// A binding of `id` that writes no `assigns` row, or that binds the module's name from a
    /// class body or a function (`global`): an `=id` escape where the name lives, so the reading
    /// takes the name as bound to something it cannot read. Any form counts (the Language
    /// Reference's list, "Binding of names"): a target of any statement, `except ... as`, a
    /// capture pattern, `class`, `def`, an import, a walrus, `del`. An assignment at module level
    /// or in a class body writes a row, and one in a function with `global` to a plain name
    /// writes a module-level row (`emit_global`); any other target shape there, and any binding
    /// in a class body with `global`, binds the module's name.
    fn emit_rebinding(&mut self, id: &str, pos: (i64, i64), at: At, assignment: bool) {
        if !self.wants(Kind::Escapes) {
            return;
        }
        let global =
            at.scope != -1 && (self.globals.get(&at.scope)).is_some_and(|names| names.contains(id));
        let row_scope = self.emits_assign(at.scope);
        let direct = matches!(
            self.path.last(),
            Some(Frame::Terminal(
                "assign-target" | "annassign-target" | "augassign-target"
            ))
        );
        // A plain-name assignment of a `global` name writes a `global` row instead, in a
        // function and (round 11, family 11) in a class body alike.
        let site = match (global, row_scope) {
            (true, _) if !(assignment && direct) => At { scope: -1, ..at },
            (false, true) if !assignment => at,
            _ => return,
        };
        self.out.escapes.push(Tag {
            site: site.site(pos),
            name: format!("={id}"),
        });
    }

    // ---- the use table ----------------------------------------------------------------------
    //
    // The use reading's second responsibility: a use is read only by an entry that accounts for
    // every protocol invocation that can receive the value or a holder of it, every slot of the
    // operation and the binding of its callee. One entry per operation (T1 to T13 of
    // `engine/round7-table.md`); anything else escapes.

    /// The name's own value. Every entry that invokes a protocol of it needs it builtin-typed.
    /// A step that takes a copy, a view, an item or a re-list out of it reads the value itself;
    /// what the step made goes where `carry` and `consume` say.
    fn read_value(
        &self,
        frames: &[Frame<'a>],
        builtin: bool,
        at: At,
        bare: bool,
        site: TextSize,
    ) -> Outcome<'a> {
        let up = |k: usize| frames.len().checked_sub(k).map(|i| frames[i]);
        let Some(first) = up(1) else {
            return Outcome::Read;
        };
        match first {
            // T1: `[*W]`, `(*W,)`.
            Frame::Step("star") => match up(2) {
                Some(Frame::Step("elt:list" | "elt:tuple")) if builtin => Outcome::Read,
                _ => Outcome::Escape,
            },
            // T2: an alias, also of a conditional's branch.
            Frame::AssignValue(targets) => alias(targets),
            Frame::AnnAssignValue(target) => alias(std::slice::from_ref(target)),
            Frame::Step("ifexp:body" | "ifexp:else") => match up(2) {
                Some(Frame::AssignValue(targets)) => alias(targets),
                Some(Frame::AnnAssignValue(target)) => alias(std::slice::from_ref(target)),
                _ => Outcome::Escape,
            },
            // A bare expression statement evaluates the name only.
            Frame::Terminal("expr") => Outcome::Read,
            // T7: a test, an iteration.
            Frame::Terminal("if-test" | "while-test" | "assert" | "for-iter")
            | Frame::Step("ifexp:test" | "comp:if" | "comp:iter")
            | Frame::Op("unary:", "not")
                if builtin =>
            {
                // Unpacking each item runs its `__iter__` (round 11, the audit).
                let iterates = matches!(
                    first,
                    Frame::Terminal("for-iter") | Frame::Step("comp:iter")
                );
                if iterates && self.unpacks_items(first) {
                    self.needs_items();
                }
                Outcome::Read
            }
            // T12: an f-string, whose other fields are literals; it formats every item.
            Frame::Step("fstr") if builtin && self.fstring_inert(site, at.scope) => {
                self.needs_items();
                Outcome::Read
            }
            Frame::Step("elt:list" | "elt:tuple") => self.in_display(frames, 2, builtin, at),
            Frame::Arg(call, index) => {
                self.value_argument(frames, call, Position::Arg(index), builtin, at)
            }
            Frame::Kw(call, keyword) => {
                self.value_argument(frames, call, Position::Keyword(keyword), builtin, at)
            }
            Frame::SubValue(subscript) => self.value_element(frames, subscript, builtin, at, bare),
            Frame::Attr(attribute) => match up(2) {
                Some(Frame::CallFunc(call)) => {
                    self.value_method(frames, attribute, call, builtin, at, bare)
                }
                // An attribute that holds no reference into a namespace (`step`).
                _ => read_if(matches!(
                    attribute,
                    "__name__" | "__qualname__" | "__module__" | "__doc__"
                )),
            },
            // T13 (and `%` of T12).
            Frame::Operand(prefix, op, node) if builtin => {
                read_if(self.operator_reads(prefix, op, node, site))
            }
            _ => Outcome::Escape,
        }
    }

    /// A value as an element of a list or tuple display, the display at `up(k)`: T3 when the
    /// display is a record's argument, T12 when it is the tuple a `%` formats; else it escapes.
    fn in_display(&self, frames: &[Frame<'a>], k: usize, builtin: bool, at: At) -> Outcome<'a> {
        let up = |k: usize| frames.len().checked_sub(k).map(|i| frames[i]);
        match up(k) {
            Some(Frame::Arg(call, _) | Frame::Kw(call, Some(_))) if self.record_call(call) => {
                self.record(frames, k, at)
            }
            Some(Frame::Operand("bin:", "%", Expr::BinOp(binary)))
                if builtin
                    && binary.left.is_string_literal_expr()
                    && matches!(&*binary.right, Expr::Tuple(tuple) if self.others_inert(&tuple.elts, at.scope)) =>
            {
                self.needs_items();
                Outcome::Read
            }
            _ => Outcome::Escape,
        }
    }

    /// Family 7: the operation runs code of every item of the value (compares, hashes, formats
    /// or releases them): the read holds only when the link proves each item inert (`$`).
    fn needs_items(&self) {
        self.relied.borrow_mut().push("$".to_string());
    }

    /// Whether every element of a display other than the use is formatted with no first-party
    /// code (`formatted_inert`).
    fn others_inert(&self, elements: &[Expr], scope: i64) -> bool {
        let site = self.stack.last().map(|(expr, _)| expr.range().start());
        (elements.iter())
            .filter(|element| site.is_none_or(|site| !element.range().contains(site)))
            .all(|element| self.formatted_inert(element, scope))
    }

    /// Whether formatting another operand runs no first-party code (family 7): a literal, or a
    /// name the inventory proves builtin-typed whose items the link proves inert for this read
    /// too (`$NAME`, round 11, family 9: formatting it runs every item's dunders).
    fn formatted_inert(&self, operand: &'a Expr, scope: i64) -> bool {
        if plain_literal(operand) {
            return true;
        }
        let Expr::Name(name) = operand else {
            return false;
        };
        if !self.kind_of(operand, scope, &[]).exact {
            return false;
        }
        self.relied.borrow_mut().push(format!("${}", name.id));
        true
    }

    /// Whether every other field of the f-string around `site` (its siblings, the format spec
    /// of each, nested fields too) is formatted with no first-party code (family 7):
    /// formatting runs none but the items'.
    fn fstring_inert(&self, site: TextSize, scope: i64) -> bool {
        let Some(fstring) = (self.stack.iter().rev()).find_map(|(expr, _)| match expr {
            Expr::FString(f) if f.range.contains(site) => Some(f),
            _ => None,
        }) else {
            return false;
        };
        fstring.value.iter().all(|part| match part {
            ast::FStringPartRef::FString(fs) => self.fields_inert(&fs.elements, site, scope),
            ast::FStringPartRef::Literal(_) => true,
        })
    }

    /// Whether each field of an f-string's elements (`fstring_inert`) is formatted with no
    /// first-party code, but the one that holds `site`, whose format spec is read the same way.
    fn fields_inert(
        &self,
        elements: &'a [InterpolatedStringElement],
        site: TextSize,
        scope: i64,
    ) -> bool {
        elements.iter().all(|element| {
            let InterpolatedStringElement::Interpolation(field) = element else {
                return true;
            };
            let own = field.expression.range().contains(site);
            let spec = (field.format_spec.as_ref())
                .is_none_or(|spec| self.fields_inert(&spec.elements, site, scope));
            (own || self.formatted_inert(&field.expression, scope)) && spec
        })
    }

    /// An operand of a comparing method (`count`, `index`, `remove`, `discard`, `get`, `pop`) is
    /// proved when it is a literal, or a dotted name the link proves inert (`&NAME`: an
    /// undecorated function, or a class whose creation and metaclass run no first-party code).
    fn operand_inert(&self, operand: &Expr) -> bool {
        if plain_literal(operand) {
            return true;
        }
        let Some(dotted) = dotted_name(operand) else {
            return false;
        };
        self.relied.borrow_mut().push(format!("&{dotted}"));
        true
    }

    /// T3: a record built by a constructor the link confirms (`record_call`) holds its
    /// arguments; an argument may be a list or tuple display of arguments or a nested record,
    /// and the outermost record is bound to one module-level name. `up(k)` is the argument frame
    /// of the first constructor.
    fn record(&self, frames: &[Frame<'a>], mut k: usize, at: At) -> Outcome<'a> {
        let up = |k: usize| frames.len().checked_sub(k).map(|i| frames[i]);
        let mut callees = Vec::new();
        loop {
            let call = match up(k) {
                Some(Frame::Arg(call, _) | Frame::Kw(call, Some(_))) if self.record_call(call) => {
                    call
                }
                _ => return Outcome::Escape,
            };
            callees.push(callee_text(call));
            match up(k + 1) {
                Some(Frame::AssignValue([Expr::Name(target)])) if at.scope == -1 => {
                    return Outcome::Record(target.id.to_string(), callees);
                }
                Some(Frame::Step("elt:list" | "elt:tuple")) => k += 2,
                Some(Frame::Arg(..) | Frame::Kw(..)) => k += 1,
                _ => return Outcome::Escape,
            }
        }
    }

    /// The value handed to a call: a record (T3) or `str.format` (T12). Every argument present
    /// must be a slot the entry names; a `*` or `**` argument never is. No builtin reads it
    /// (round 9: no builtin reader or callee is resolved but a record's class and
    /// `dataclasses.replace`).
    fn value_argument(
        &self,
        frames: &[Frame<'a>],
        call: &'a ast::ExprCall,
        position: Position<'a>,
        builtin: bool,
        at: At,
    ) -> Outcome<'a> {
        // T3: `**X` of a builtin-typed dict hands a record constructor X's items as arguments.
        let callee = callee_text(call);
        let positional = !call.arguments.args.iter().any(Expr::is_starred_expr);
        if position == Position::Keyword(None)
            && builtin
            && positional
            && self.record_callee(&callee)
            && self.resolve(&callee).as_deref() != Some("dataclasses.replace")
        {
            return Outcome::Read;
        }
        if has_star_arguments(call) {
            return Outcome::Escape;
        }
        if self.record_call(call) {
            return self.record(frames, 1, at);
        }
        let site = self.stack.last().map(|(expr, _)| expr.range().start());
        let others = (call.arguments.args.iter())
            .chain(call.arguments.keywords.iter().map(|keyword| &keyword.value))
            .filter(|value| site.is_none_or(|site| !value.range().contains(site)))
            .all(|value| self.formatted_inert(value, at.scope));
        if builtin && is_format_call(call) && others {
            self.needs_items();
            return Outcome::Read;
        }
        Outcome::Escape
    }

    /// T11 and T9: an element of the value. A store or a `del` of it by a module-level
    /// statement on the bare name changes the name in place (the assignment row is the change);
    /// a load by an index or a slice of a builtin-typed value takes an item or a copy (`step`).
    fn value_element(
        &self,
        frames: &[Frame<'a>],
        subscript: &'a ast::ExprSubscript,
        builtin: bool,
        at: At,
        bare: bool,
    ) -> Outcome<'a> {
        let up = |k: usize| frames.len().checked_sub(k).map(|i| frames[i]);
        let statement = builtin && bare && at.scope == -1;
        // Family 7: an index or slice of literals runs no `__index__`; a store or a `del`
        // releases the items it displaces; a key that is no index (a dict's) compares the keys.
        let index = index_literal(&subscript.slice);
        match up(2) {
            Some(Frame::Terminal("assign-target" | "annassign-target" | "del"))
                if statement && (index || plain_literal(&subscript.slice)) =>
            {
                self.needs_items();
                Outcome::Read
            }
            Some(Frame::Terminal(text)) if text.ends_with("-target") || text == "del" => {
                Outcome::Escape
            }
            _ if builtin && subscript.ctx.is_load() && index => Outcome::Read,
            _ if builtin && subscript.ctx.is_load() && plain_literal(&subscript.slice) => {
                self.needs_items();
                Outcome::Read
            }
            _ => Outcome::Escape,
        }
    }

    /// A method of the value: a change by a module-level statement on the bare name (T11, which
    /// writes the mutation row), a reading method (T10), or a copy, a view, `.get()` or `.pop()`,
    /// whose result goes where `step` says.
    fn value_method(
        &self,
        frames: &[Frame<'a>],
        attribute: &str,
        call: &'a ast::ExprCall,
        builtin: bool,
        at: At,
        bare: bool,
    ) -> Outcome<'a> {
        let up = |k: usize| frames.len().checked_sub(k).map(|i| frames[i]);
        if !builtin || has_star_arguments(call) {
            return Outcome::Escape;
        }
        let args = call.arguments.args.len();
        let keywords = !call.arguments.keywords.is_empty();
        let statement = bare
            && at.scope == -1
            && self.statement.is_some()
            && matches!(up(3), Some(Frame::Terminal("expr")));
        // Family 7: an operand is a literal (an index one of `index_literal`), and a method
        // that compares, hashes or releases items needs every item proved (`needs_items`).
        let arguments = &call.arguments.args;
        let literal = |position: usize| {
            arguments
                .get(position)
                .is_none_or(|a| self.operand_inert(a))
        };
        let index = |position: usize| arguments.get(position).is_none_or(index_literal);
        // `extend` and `update` iterate their argument: a display, a literal or a
        // builtin-typed value, whose iteration runs no code.
        let scope = at.scope;
        let iterated = |position: usize| {
            arguments.get(position).is_none_or(|argument| {
                matches!(
                    argument,
                    Expr::List(_) | Expr::Tuple(_) | Expr::Set(_) | Expr::Dict(_)
                ) || plain_literal(argument)
                    || self.kind_of(argument, scope, &[]).exact
            })
        };
        let outcome = match attribute {
            "append" if statement && args == 1 && !keywords => return Outcome::Changed(call),
            "extend" if statement && args == 1 && !keywords && iterated(0) => {
                return Outcome::Changed(call);
            }
            "add" if statement && args == 1 && !keywords => Outcome::Changed(call),
            "insert" if statement && args == 2 && !keywords && index(0) => {
                return Outcome::Changed(call);
            }
            "update" if statement && args <= 1 && iterated(0) => Outcome::Changed(call),
            "copy" | "keys" | "values" | "items" | "reverse" if args == 0 && !keywords => {
                return Outcome::Read;
            }
            "pop" if args <= 1 && !keywords && index(0) => Outcome::Read,
            "get" | "pop" if args <= 2 && !keywords && literal(0) && literal(1) => Outcome::Read,
            "clear" | "sort" if args == 0 && !keywords => Outcome::Read,
            "count" | "remove" | "discard" if args == 1 && !keywords && literal(0) => Outcome::Read,
            "index"
                if (1..=3).contains(&args) && !keywords && literal(0) && index(1) && index(2) =>
            {
                Outcome::Read
            }
            _ => return Outcome::Escape,
        };
        self.needs_items();
        outcome
    }

    /// T13 and `%` of T12, on a builtin-typed value: `X + D` with D a list or tuple display (its
    /// result goes where `step` says); `"lit" % X`; a comparison by `==`, `!=`, `in`, `not in`
    /// with literals, or by `is`/`is not` with anything. No other operand is read (round 9: a
    /// name operand is not). `site` tells the use's own operand from the others.
    fn operator_reads(&self, prefix: &str, op: &str, node: &'a Expr, site: TextSize) -> bool {
        let other = |operand: &Expr| !operand.range().contains(site);
        match (prefix, node) {
            ("bin:", Expr::BinOp(binary)) if op == "+" => [&*binary.left, &*binary.right]
                .into_iter()
                .filter(|operand| other(operand))
                .all(|operand| matches!(operand, Expr::List(_) | Expr::Tuple(_))),
            ("bin:", Expr::BinOp(binary)) if op == "%" => {
                let read = binary.left.is_string_literal_expr();
                if read {
                    self.needs_items();
                }
                read
            }
            ("cmp:", Expr::Compare(compare)) => {
                let identity =
                    (compare.ops.iter()).all(|op| matches!(op, ast::CmpOp::Is | ast::CmpOp::IsNot));
                let plain = compare.ops.iter().all(|op| {
                    matches!(
                        op,
                        ast::CmpOp::Eq
                            | ast::CmpOp::NotEq
                            | ast::CmpOp::In
                            | ast::CmpOp::NotIn
                            | ast::CmpOp::Is
                            | ast::CmpOp::IsNot
                    )
                });
                let mut others = compare.operands.iter().filter(|o| other(o));
                let read = identity || (plain && others.all(plain_literal));
                if read && !identity {
                    self.needs_items();
                }
                read
            }
            _ => false,
        }
    }

    /// A class this file defines, or a record: it holds what its body binds or its arguments.
    /// T3 takes either as a record's argument, T4 a record as `dataclasses.replace`'s; a class
    /// as a base runs its creation hooks (limit 1). Any other use escapes.
    fn read_holder(&self, frames: &[Frame<'a>], record: bool, at: At) -> Outcome<'a> {
        let up = |k: usize| frames.len().checked_sub(k).map(|i| frames[i]);
        match up(1) {
            Some(Frame::Arg(call, _) | Frame::Kw(call, Some(_)))
                if !has_star_arguments(call) && self.record_call(call) =>
            {
                self.record(frames, 1, at)
            }
            Some(Frame::Arg(call, 0)) if record && self.replace_call(call) => match up(2) {
                Some(Frame::AssignValue([Expr::Name(target)])) if at.scope == -1 => {
                    Outcome::Record(target.id.to_string(), vec![callee_text(call)])
                }
                _ => Outcome::Escape,
            },
            Some(Frame::Step("elt:list" | "elt:tuple")) => self.in_display(frames, 2, false, at),
            _ => Outcome::Escape,
        }
    }

    /// A call of a record constructor T3 reads: a capitalised first-party class an import binds
    /// (the link confirms it is a bare class), not `dataclasses.replace`, with no `*` or `**`.
    fn record_call(&self, call: &ast::ExprCall) -> bool {
        let callee = callee_text(call);
        !has_star_arguments(call)
            && self.record_callee(&callee)
            && self.resolve(&callee).as_deref() != Some("dataclasses.replace")
    }

    /// T4's call: `dataclasses.replace` (a unique, valid binding) with the record as its only
    /// positional argument and named keywords.
    fn replace_call(&self, call: &ast::ExprCall) -> bool {
        self.resolve(&callee_text(call)).as_deref() == Some("dataclasses.replace")
            && call.arguments.args.len() == 1
            && !has_star_arguments(call)
    }

    /// The full name a dotted name of the code stands for: through the import that binds its
    /// head (`import sys as s`: `s.modules` is `sys.modules`), or a builtin's (`builtins.len`)
    /// when the file binds the head nowhere. None when the binding is not unique or not still
    /// valid: the file binds the head itself too (`class copy`, `def copy`), patches an attribute
    /// of it (`copy.copy = f`), patches builtins (`builtins.sorted = f`, `__builtins__`), or
    /// star-imports a first-party module that may bind a bare name; or for a relative import.
    fn resolve(&self, dotted: &str) -> Option<String> {
        let (head, rest) = match dotted.split_once('.') {
            Some((head, rest)) => (head, Some(rest)),
            None => (dotted, None),
        };
        self.relied.borrow_mut().push(head.to_string());
        if self.binds_name(head) || self.patched_heads.contains(head) || self.patched_any {
            return None;
        }
        let base = match self.bound.get(head) {
            Some(binding) => binding.origin()?,
            None if self.star_first_party || self.builtins_patched() => return None,
            None => format!("builtins.{head}"),
        };
        let full = match rest {
            Some(rest) => format!("{base}.{rest}"),
            None => base,
        };
        // A module patched under another name (`import copy as c; c.copy = f`) is patched for
        // every name that reaches it.
        let patched = (self.patched_heads.iter())
            .filter_map(|head| self.bound.get(head).and_then(super::defs::Binding::origin))
            .any(|module| full == module || full.starts_with(&format!("{module}.")));
        (!patched).then_some(full)
    }

    /// Whether the file patches builtins: it uses `__builtins__`, stores into a module it cannot
    /// name (`patched_any`), or stores an attribute of a name an import binds to `builtins` or
    /// to anything of it (`from builtins import __dict__`).
    fn builtins_patched(&self) -> bool {
        self.patched_any
            || (self.patched_heads.iter()).any(|head| {
                let origin = self.bound.get(head).and_then(super::defs::Binding::origin);
                origin.is_some_and(|o| o == "builtins" || o.starts_with("builtins."))
            })
    }

    /// Whether the file binds a name itself anywhere, in any scope, by any form but an import
    /// (`others`): a store, a `del`, a walrus, a capture pattern, `except ... as`, a def, a
    /// class, `type`, `global`, `nonlocal`.
    fn binds_name(&self, name: &str) -> bool {
        self.others.contains_key(name)
    }

    /// Whether a callee may build a record: a capitalised first-party name an import binds
    /// (`QueueBinding(...)`, `registration.QueueBinding(...)`), or `dataclasses.replace`. The link
    /// confirms the name is a class (`escapes` rows name the callees).
    fn record_callee(&self, callee: &str) -> bool {
        if self.resolve(callee).as_deref() == Some("dataclasses.replace") {
            return true;
        }
        let head = callee.split('.').next().unwrap_or_default();
        let last = callee.rsplit('.').next().unwrap_or_default();
        // A unique, still-valid binding: no other binding or patch of the head in the file. A
        // relative import is first-party too, though `resolve` gives it no full name.
        let first_party = self
            .bound
            .get(head)
            .is_some_and(|binding| binding.first_party);
        let valid = !self.binds_name(head) && !self.patched_heads.contains(head);
        first_party && valid && last.starts_with(|c: char| c.is_ascii_uppercase())
    }

    /// The def index of the class named `name` directly in the scope `parent` (-1: the module).
    fn class_in(&self, parent: i64, name: &str) -> Option<i64> {
        (self.defs.entries.iter().enumerate()).find_map(|(index, entry)| match entry.node {
            DefNode::Class(c) if entry.parent == parent && c.name.as_str() == name => {
                Some(index as i64)
            }
            _ => None,
        })
    }

    fn expr(&mut self, expr: &'a Expr, at: At) {
        self.stack.push((expr, self.path.len()));
        self.walk_expr(expr, at);
        self.stack.pop();
    }

    #[expect(clippy::too_many_lines, reason = "one arm per kind of syntax node")]
    fn walk_expr(&mut self, expr: &'a Expr, at: At) {
        self.emit_mention(expr, at);
        self.emit_module_reads(expr, at);
        self.emit_computed_value(expr, at);
        self.emit_store(expr, at);
        match expr {
            Expr::Call(call) => {
                self.emit_call(call, at);
                self.child(Frame::CallFunc(call), &call.func, at);
                for (i, arg) in call.arguments.args.iter().enumerate() {
                    self.child(Frame::Arg(call, i), arg, at);
                }
                for kw in &call.arguments.keywords {
                    let name = kw.arg.as_ref().map(ruff_python_ast::Identifier::as_str);
                    self.child(Frame::Kw(call, name), &kw.value, at);
                }
            }
            Expr::StringLiteral(s) => self.emit_string(s, at),
            Expr::Name(n) => self.emit_ref(n, at),
            Expr::Dict(d) => {
                self.emit_watched(d, at);
                for item in &d.items {
                    if let Some(key) = &item.key {
                        self.child(Frame::Step("dict:key"), key, at);
                    }
                    let frame = match &item.key {
                        None => Frame::Step("dict:**"),
                        Some(Expr::StringLiteral(k)) if is_identifier(k.value.to_str()) => {
                            Frame::DictVal(k.value.to_str())
                        }
                        Some(_) => Frame::Step("dict:val"),
                    };
                    self.child(frame, &item.value, at);
                }
            }
            Expr::BoolOp(b) => {
                for v in &b.values {
                    self.child(Frame::Op("bool:", boolop(b.op)), v, at);
                }
            }
            Expr::Named(n) => {
                self.child(Frame::Step("walrus-target"), &n.target, at);
                self.child(Frame::Walrus(name_id(&n.target)), &n.value, at);
            }
            Expr::BinOp(b) => {
                let step = Frame::Operand("bin:", binop(b.op), expr);
                self.child(step, &b.left, at);
                self.child(step, &b.right, at);
            }
            Expr::UnaryOp(u) => self.child(Frame::Op("unary:", unaryop(u.op)), &u.operand, at),
            Expr::Lambda(l) => {
                for param in l.parameters.iter().flat_map(|p| p.iter()) {
                    self.opt_child(Frame::Step("lambda:default"), param.default(), at);
                }
                let elements = self.elements.len();
                for param in l.parameters.iter().flat_map(|p| p.iter()) {
                    self.elements.push(ElementOf {
                        scope: at.scope,
                        variable: param.name().as_str(),
                        from: Element::Other,
                    });
                }
                self.child(Frame::Step("lambda"), &l.body, at);
                self.elements.truncate(elements);
            }
            Expr::If(i) => {
                self.child(Frame::Step("ifexp:test"), &i.test, at);
                self.child(Frame::Step("ifexp:body"), &i.body, at);
                self.child(Frame::Step("ifexp:else"), &i.orelse, at);
            }
            Expr::Set(s) => self.elts(&s.elts, "elt:set", at),
            Expr::List(l) => self.elts(&l.elts, "elt:list", at),
            Expr::Tuple(t) => self.elts(&t.elts, "elt:tuple", at),
            Expr::ListComp(ast::ExprListComp {
                elt, generators, ..
            })
            | Expr::SetComp(ast::ExprSetComp {
                elt, generators, ..
            })
            | Expr::Generator(ast::ExprGenerator {
                elt, generators, ..
            }) => {
                let elements = self.elements.len();
                let items = self.items.len();
                self.comprehension_elements(generators, at.scope);
                self.comprehension_items(generators, at.scope);
                self.child(Frame::Step("comp:elt"), elt, at);
                self.generators(generators, at);
                self.elements.truncate(elements);
                self.items.truncate(items);
            }
            Expr::DictComp(c) => {
                let elements = self.elements.len();
                let items = self.items.len();
                self.comprehension_elements(&c.generators, at.scope);
                self.comprehension_items(&c.generators, at.scope);
                self.opt_child(Frame::Step("comp:key"), c.key.as_deref(), at);
                self.child(Frame::Step("comp:val"), &c.value, at);
                self.generators(&c.generators, at);
                self.elements.truncate(elements);
                self.items.truncate(items);
            }
            Expr::Await(a) => self.child(Frame::Step("await"), &a.value, at),
            Expr::Yield(y) => self.opt_child(Frame::Step("yield"), y.value.as_deref(), at),
            Expr::YieldFrom(y) => self.child(Frame::Step("yieldfrom"), &y.value, at),
            Expr::Compare(c) => {
                self.child(Frame::Operand("cmp:", "left", expr), &c.operands[0], at);
                for (op, operand) in c.ops.iter().zip(c.operands[1..].iter()) {
                    self.child(Frame::Operand("cmp:", cmpop(*op), expr), operand, at);
                }
            }
            Expr::FString(f) => {
                for part in &f.value {
                    if let ast::FStringPartRef::FString(fs) = part {
                        self.interpolations(&fs.elements, "fstr", at);
                    }
                }
            }
            Expr::TString(t) => {
                for ts in &t.value {
                    self.interpolations(&ts.elements, "tstr", at);
                }
            }
            Expr::Attribute(a) => self.child(Frame::Attr(a.attr.as_str()), &a.value, at),
            Expr::Subscript(s) => {
                self.child(Frame::SubValue(s), &s.value, at);
                self.child(Frame::Operand("slice", "", expr), &s.slice, at);
            }
            Expr::Starred(s) => self.child(Frame::Step("star"), &s.value, at),
            Expr::Slice(s) => {
                self.opt_child(Frame::Step("slice-part"), s.lower.as_deref(), at);
                self.opt_child(Frame::Step("slice-part"), s.upper.as_deref(), at);
                self.opt_child(Frame::Step("slice-part"), s.step.as_deref(), at);
            }
            _ => {}
        }
    }

    fn elts(&mut self, elts: &'a [Expr], step: &'static str, at: At) {
        for e in elts {
            self.child(Frame::Step(step), e, at);
        }
    }

    fn generators(&mut self, gens: &'a [ast::Comprehension], at: At) {
        for g in gens {
            self.child(Frame::Step("comp:target"), &g.target, at);
            self.child(Frame::Step("comp:iter"), &g.iter, at);
            for cond in &g.ifs {
                self.child(Frame::Step("comp:if"), cond, at);
            }
        }
    }

    /// A format spec is a `JoinedStr` in `CPython`: nested fields step `fstr`. An f-string spec slot
    /// is transparent; a t-string `Interpolation.format_spec` slot adds its own `tstr` step.
    fn interpolations(
        &mut self,
        elements: &'a [InterpolatedStringElement],
        step: &'static str,
        at: At,
    ) {
        for el in elements {
            let InterpolatedStringElement::Interpolation(i) = el else {
                continue;
            };
            self.child(Frame::Step(step), &i.expression, at);
            let Some(spec) = &i.format_spec else {
                continue;
            };
            if step == "tstr" {
                self.path.push(Frame::Step("tstr"));
                self.interpolations(&spec.elements, "fstr", at);
                self.path.pop();
            } else {
                self.interpolations(&spec.elements, "fstr", at);
            }
        }
    }

    /// What the variables of a `for` take (`ElementOf`): a body that binds the variable again
    /// makes it a value the walk cannot name.
    fn loop_elements(&mut self, target: &'a Expr, iter: &'a Expr, scope: i64, body: &'a [Stmt]) {
        if !self.wants(Kind::Computed) {
            return;
        }
        let from = match target {
            Expr::Name(variable) if !rebinds(body, variable.id.as_str(), self.defs) => {
                self.element_from(iter, scope)
            }
            _ => Element::Other,
        };
        self.push_elements(target, scope, from);
    }

    /// What the variables of each generator of a comprehension take, the generators in order, so
    /// one that loops over an earlier one's variable takes a value the walk cannot name.
    fn comprehension_elements(&mut self, generators: &'a [ast::Comprehension], scope: i64) {
        if !self.wants(Kind::Computed) {
            return;
        }
        for generator in generators {
            let from = self.element_from(&generator.iter, scope);
            self.push_elements(&generator.target, scope, from);
        }
    }

    /// The variables of a comprehension's generators, each an item of what its generator
    /// iterates (`kind_of`, read with the variables of the generators before it). A variable of
    /// no source hides a name of the same spelling.
    fn comprehension_items(&mut self, generators: &'a [ast::Comprehension], scope: i64) {
        if !self.wants(Kind::Escapes) {
            return;
        }
        for generator in generators {
            let iterated = self.kind_of(&generator.iter, scope, &self.items);
            let mut names = Vec::new();
            target_names(&generator.target, &mut names);
            for name in names {
                self.items.push((name, Shape::item_of(&iterated.sources)));
            }
        }
    }

    /// Each name a loop target binds, taking `from` when the target is one plain name.
    fn push_elements(&mut self, target: &'a Expr, scope: i64, from: Element<'a>) {
        match target {
            Expr::Name(variable) => self.elements.push(ElementOf {
                scope,
                variable: variable.id.as_str(),
                from,
            }),
            Expr::Tuple(t) => t
                .elts
                .iter()
                .for_each(|e| self.push_elements(e, scope, Element::Other)),
            Expr::List(l) => l
                .elts
                .iter()
                .for_each(|e| self.push_elements(e, scope, Element::Other)),
            Expr::Starred(s) => self.push_elements(&s.value, scope, Element::Other),
            _ => {}
        }
    }

    /// What a loop over `iter` hands its variable: each item of a name no loop around binds, each
    /// string of a literal of string literals, else a value the walk cannot name.
    fn element_from(&self, iter: &'a Expr, scope: i64) -> Element<'a> {
        if let Expr::Name(name) = iter {
            let name = name.id.as_str();
            let looped = self
                .elements
                .iter()
                .any(|e| e.scope == scope && e.variable == name);
            return if looped {
                Element::Other
            } else {
                Element::Of(name)
            };
        }
        match literal_elements(iter) {
            Some(elts) if elts.iter().all(Expr::is_string_literal_expr) => Element::Strings,
            _ => Element::Other,
        }
    }

    /// Whether the def at `scope` binds `name` itself (a parameter, or any binding in its body),
    /// so a load of it there reads no module-level name.
    fn binds_locally(&self, scope: i64, name: &str) -> bool {
        if scope < 0 {
            return false;
        }
        match self.defs.entries[scope as usize].node {
            DefNode::Func(f) => {
                let parameter = f.parameters.iter().any(|p| p.name().as_str() == name);
                parameter || rebinds(&f.body, name, self.defs)
            }
            DefNode::Class(c) => rebinds(&c.body, name, self.defs),
        }
    }

    /// The pieces of an f-string that starts with a field (`f"{mod.__name__}.x"`): each literal
    /// text, each field that is a plain name or attribute chain (no conversion, format spec or
    /// `=`) whose root a load at `scope` reads at module level, and null for any other field.
    /// None for anything else, so a literal head stays `h`'s.
    fn fstring_pieces(&self, expr: &Expr, scope: i64) -> Option<Vec<Option<Piece>>> {
        let Expr::FString(fstring) = expr else {
            return None;
        };
        let mut pieces = Vec::new();
        for part in &fstring.value {
            let elements = match part {
                ast::FStringPartRef::Literal(literal) => {
                    pieces.push(Some(Piece::Text {
                        s: literal.value.to_string(),
                    }));
                    continue;
                }
                ast::FStringPartRef::FString(fs) => &fs.elements,
            };
            for element in elements {
                let piece = match element {
                    InterpolatedStringElement::Literal(literal) => Some(Piece::Text {
                        s: literal.value.to_string(),
                    }),
                    InterpolatedStringElement::Interpolation(field) => {
                        self.field_chain(field, scope)
                    }
                };
                pieces.push(piece);
            }
        }
        matches!(pieces.first(), Some(Some(Piece::Chain(_)))).then_some(pieces)
    }

    /// A plain f-string field's chain (`{mod.__name__}`), when its root reads the module's
    /// binding at `scope`: no function scope around it, nor the class body it sits in, nor a loop
    /// or comprehension around it binds the root, and no scope of the file declares it `global`
    /// (`global mod` lets a function rebind `mod`). A bare name other than `__name__` (a
    /// constant) must be bound exactly once in the file.
    fn field_chain(&self, field: &ast::InterpolatedElement, scope: i64) -> Option<Piece> {
        let plain = field.conversion == ast::ConversionFlag::None
            && field.format_spec.is_none()
            && field.debug_text.is_none();
        let chain = chain_text(&field.expression).filter(|_| plain)?;
        let root = chain.split('.').next().unwrap_or_default();
        if self.sequences.declared_global(root) {
            return None;
        }
        if root == chain && root != "__name__" && !self.sequences.bound_once(root) {
            return None;
        }
        let looped = self.elements.iter().any(|e| e.variable == root);
        let local = (self.defs.ancestry(scope).into_iter())
            .filter(|at| *at >= 0)
            .enumerate()
            .any(|(i, at)| (i == 0 || !self.defs.is_class(at)) && self.binds_locally(at, root));
        (!looped && !local).then_some(Piece::Chain(chain))
    }

    /// The name a value is an element of (`Computed`): the variable of the innermost loop or
    /// comprehension that binds it, over a module-level name, or `name[...]`; empty when it is
    /// none. None for an element of a literal of string literals.
    fn sequence_of(&self, value: &'a Expr, scope: i64) -> Option<String> {
        let sequence = match value {
            Expr::Name(variable) => {
                let variable = variable.id.as_str();
                let found = self
                    .elements
                    .iter()
                    .rev()
                    .find(|e| e.scope == scope && e.variable == variable);
                match found.map(|e| e.from) {
                    Some(Element::Of(name)) => name,
                    Some(Element::Strings) => return None,
                    _ => return Some(String::new()),
                }
            }
            Expr::Subscript(s) => match &*s.value {
                Expr::Name(name) => name.id.as_str(),
                _ => return Some(String::new()),
            },
            _ => return Some(String::new()),
        };
        if self.binds_locally(scope, sequence) {
            return Some(String::new());
        }
        Some(sequence.to_string())
    }

    // ---- module values (round 9, part B and C) -----------------------------------------------
    //
    // The evidence the link needs before it trusts a record's class, `dataclasses.replace`, or
    // a class body read back: every use, in any scope, of a value that may be a module, a class
    // or a function, in a place that is no attribute read and no call. Each such use is a `!`
    // row (one per text and scope): `!TEXT` names the value as the file's lookup reads it,
    // `!TEXT@CALLEE` a value handed to a record constructor, `!TEXT#default` a dataclass default,
    // `!:MODULE` a module a literal import names, `!.` the file's own module, `!*` any module.

    /// A load of a name that may be a module, a class or a function: an import in any scope, a
    /// class or a def at module level, or a builtin's name. Its attribute chain of plain loads is
    /// the value; where the chain sits decides (`accounted`). A builtin only counts through
    /// `__self__`, `__dict__` or `__globals__` (any module).
    fn emit_module_value(&mut self, name: &'a ast::ExprName, at: At) {
        if !self.wants(Kind::Escapes) || name.ctx != ExprContext::Load || at.flags & TYPE_ONLY != 0
        {
            return;
        }
        let id = name.id.as_str();
        let defined = (self.defs.entries.iter()).any(|entry| {
            entry.parent == -1
                && match entry.node {
                    DefNode::Func(f) => f.name.as_str() == id,
                    DefNode::Class(c) => c.name.as_str() == id,
                }
        });
        let root = self.bound.contains_key(id) || defined;
        let builtin = !root
            && !self.binds_name(id)
            && !self.parameters.contains(id)
            && !self.star_import
            && !self.items.iter().any(|(variable, _)| *variable == id);
        if !root && !builtin {
            return;
        }
        let mut index = self.stack.len() - 1;
        let mut text = id.to_string();
        let mut dunder = false;
        let mut through = false;
        while index > 0 {
            let Some((attr, load)) = self.read_attribute(index - 1) else {
                // `getattr(x, <computed>)`: any attribute, a namespace among them.
                if self.computed_getattr(index - 1) {
                    dunder = true;
                    through = true;
                }
                break;
            };
            let plain =
                !(attr.starts_with("__") && attr.ends_with("__")) || PLAIN_DUNDERS.contains(&attr);
            if !plain || !load {
                dunder = matches!(attr, "__self__" | "__dict__" | "__globals__");
                // Through a namespace: the chain from here reaches `__dict__`, `__globals__` or
                // `__self__` (`f.__globals__`, `C.__init__.__globals__`).
                through = !plain && self.reaches_namespace(index - 1);
                break;
            }
            text = format!("{text}.{attr}");
            index -= 1;
        }
        let pos = self.lines.pos(name.range.start());
        if builtin {
            if dunder {
                self.emit_value_row(at, pos, "*".to_string());
            }
            return;
        }
        let frames = &self.path[..self.stack[index].1];
        // `sys.modules["m"]`: the module a literal key names, whatever reads it.
        if let Some(Frame::SubValue(subscript)) = frames.last()
            && self.is_modules(self.stack[index].0)
        {
            match &*subscript.slice {
                Expr::StringLiteral(key) => {
                    return self.emit_value_row(at, pos, format!(":{}", key.value.to_str()));
                }
                // The file's own module, and `follow` reads what is done with it.
                Expr::Name(key)
                    if key.id.as_str() == "__name__" && !self.binds_name("__name__") =>
                {
                    return self.emit_value_row(at, pos, ".".to_string());
                }
                // Any module: `follow` reads what is done with it; the file's records fail.
                _ => return self.emit_value_row(at, pos, "*".to_string()),
            }
        }
        // Through a dunder (`f.__globals__`, `C.__dict__`): what the value's namespace reaches.
        if through {
            return self.emit_value_row(at, pos, format!("{text}%"));
        }
        let Some(marker) = self.accounted(frames, at) else {
            return;
        };
        self.emit_value_row(at, pos, format!("{text}{marker}"));
    }

    /// A value only a call or an import names. `x.__self__` of anything but a name
    /// `emit_module_value` reads is any module (the file's own records). `globals()`, and
    /// `vars()` at module level, are the file's own module. A call of `__import__` or
    /// `import_module`, `sys.modules[key]` and `x.__globals__` of a value no root names are
    /// module values (round 9b, `follow`): a literal names the module, anything else may be any
    /// module. A store into `sys.modules[key]` replaces the module a literal key names (every
    /// read of it is unread), the file's own for `__name__`, any for another key.
    #[expect(clippy::too_many_lines, reason = "one arm per kind of syntax node")]
    fn emit_computed_value(&mut self, expr: &'a Expr, at: At) {
        if !self.wants(Kind::Escapes) || at.flags & TYPE_ONLY != 0 {
            return;
        }
        self.key_names.borrow_mut().clear();
        let pos = self.lines.pos(expr.range().start());
        let any = Tracked {
            module: None,
            member: Member::Module,
        };
        let stored = matches!(expr, Expr::Name(name) if name.ctx != ExprContext::Load);
        if !stored && self.is_sys_modules(expr, at.scope) {
            return self.emit_modules_use(at, pos);
        }
        let (limits, import_rows): (Vec<String>, Vec<String>) = (self.import_system(expr, at))
            .into_iter()
            .partition(|row| row.starts_with('%'));
        for row in limits {
            let name = self.limit_row(at, &row[1..]);
            self.out.escapes.push(Tag {
                site: at.site(pos),
                name,
            });
        }
        if !import_rows.is_empty() {
            for row in import_rows {
                self.emit_value_row(at, pos, row);
            }
            return;
        }
        match expr {
            // `patch.dict("sys.modules", ...)`: `sys.modules` named by a string, the keys it
            // stores; handed to anything else, any module.
            Expr::StringLiteral(text)
                if text.value.to_str() == "sys.modules"
                    && matches!(self.path.last(), Some(Frame::Arg(..) | Frame::Kw(..))) =>
            {
                let keys = match self.path.last() {
                    Some(Frame::Arg(call, 0)) if self.patch_dict(call) => {
                        self.patch_dict_keys(call, at.scope)
                    }
                    _ => vec![None],
                };
                for key in keys {
                    let row = self.keyed(format!("+{}:*", key.unwrap_or_default()));
                    self.emit_value_row(at, pos, row);
                }
            }
            _ if let Some((value, "__self__")) = self.dunder_read(expr) => {
                if !self.rooted(value) {
                    self.emit_value_row(at, pos, "*".to_string());
                }
            }
            _ if let Some((value, "__globals__" | "?")) = self.dunder_read(expr) => {
                // A function the file names: its module (`@` and the name, which the link
                // resolves); anything else: any module.
                let tracked = match dotted_name(value) {
                    Some(named) if self.rooted(value) => Tracked {
                        module: Some(format!("@{named}")),
                        member: Member::Module,
                    },
                    _ => {
                        self.emit_value_row(at, pos, "*".to_string());
                        any
                    }
                };
                let tracked = Tracked {
                    member: Member::Namespace,
                    ..tracked
                };
                self.follow(tracked, at, pos);
            }
            Expr::Subscript(subscript)
                if self.is_modules(&subscript.value)
                    || self.is_sys_modules(&subscript.value, at.scope) =>
            {
                let module = match &*subscript.slice {
                    key if self.literal_text(key, at.scope, 0).is_some() => {
                        self.literal_text(key, at.scope, 0)
                    }
                    Expr::Name(name)
                        if name.id.as_str() == "__name__" && !self.binds_name("__name__") =>
                    {
                        Some(".".to_string())
                    }
                    _ => None,
                };
                // Limit 10: `del sys.modules[key]` publishes no value.
                if subscript.ctx.is_del() {
                    return self.emit_limit(at, pos, 10, "`del sys.modules[...]`", MODULES_REMOVED);
                }
                if !subscript.ctx.is_load() {
                    let row = self.keyed(format!("+{}:*", module.unwrap_or_default()));
                    return self.emit_value_row(at, pos, row);
                }
                if module.as_deref() == Some(".") {
                    return self.emit_value_row(at, pos, ".".to_string());
                }
                self.follow(
                    Tracked {
                        module,
                        member: Member::Module,
                    },
                    at,
                    pos,
                );
            }
            Expr::Name(name) if name.ctx == ExprContext::Load => {
                let id = name.id.as_str();
                let tracked = (self.computed.get(&(at.scope, id)))
                    .or_else(|| {
                        (at.scope != -1 && !self.binds_locally(at.scope, id))
                            .then(|| self.computed.get(&(-1, id)))
                            .flatten()
                    })
                    .cloned();
                if let Some(tracked) = tracked {
                    self.follow(tracked, at, pos);
                }
            }
            Expr::Call(call) => {
                let callee = callee_text(call);
                let last = callee.rsplit('.').next().unwrap_or_default();
                let bare = !self.binds_name(last) && !self.bound.contains_key(last);
                let own = match last {
                    "globals" => bare && callee == "globals",
                    "vars" => {
                        bare && callee == "vars" && call.arguments.is_empty() && at.scope == -1
                    }
                    _ => false,
                };
                if own {
                    return self.emit_value_row(at, pos, ".".to_string());
                }
                if !matches!(last, "__import__" | "import_module") {
                    return;
                }
                let module = match call.arguments.args.first() {
                    Some(Expr::StringLiteral(literal))
                        if !literal.value.to_str().starts_with('.') =>
                    {
                        Some(literal.value.to_str().to_string())
                    }
                    _ => None,
                };
                // The file's own records: a use that is no attribute read and no call.
                let mut index = self.stack.len() - 1;
                while index > 0 {
                    match self.read_attribute(index - 1) {
                        Some((attr, true))
                            if !(attr.starts_with("__") && attr.ends_with("__"))
                                || PLAIN_DUNDERS.contains(&attr) =>
                        {
                            index -= 1;
                        }
                        _ => break,
                    }
                }
                let frames = &self.path[..self.stack[index].1];
                if self.accounted(frames, at).is_some() {
                    let row = match &module {
                        Some(module) => format!(":{module}"),
                        None => "*".to_string(),
                    };
                    self.emit_value_row(at, pos, row);
                }
                self.follow(
                    Tracked {
                        module,
                        member: Member::Module,
                    },
                    at,
                    pos,
                );
            }
            _ => {}
        }
    }

    /// A use of `sys.modules` itself (family 2): every write into it is a publication. Reads:
    /// names only (`modules_names_only`), `keys` and `__contains__`, the module-level alias the
    /// inventory tracks, a bare statement, `is`. `get` and `__getitem__` give the module a key
    /// names, `values` and `items` any module (`follow`). A key store by a method (`update`,
    /// `__ior__`, `__setitem__`, `setdefault`, `pop`, `__delitem__`) replaces the module each
    /// key names (`+KEY:*`); `update` takes a dict display's keys and its keywords. Any other use
    /// (`popitem`, `clear`, another method, passed, stored, bound again) may replace any module
    /// (`+:*`). A subscript is `emit_computed_value`'s, `|=` the statement's (`emit_modules_or`).
    fn emit_modules_use(&mut self, at: At, pos: (i64, i64)) {
        let n = self.path.len();
        let frame = |back: usize| n.checked_sub(back).map(|i| self.path[i]);
        let any = Tracked {
            module: None,
            member: Member::Module,
        };
        let keys: Vec<Option<String>> = match frame(1) {
            Some(Frame::SubValue(_) | Frame::Terminal("expr" | "augassign-target")) => return,
            Some(Frame::Operand("cmp:", _, Expr::Compare(compare)))
                if (compare.ops.iter())
                    .all(|op| matches!(op, ast::CmpOp::Is | ast::CmpOp::IsNot)) =>
            {
                return;
            }
            _ if self.modules_names_only() => return,
            Some(Frame::AssignValue([Expr::Name(alias)]))
                if at.scope == -1 && self.sys_aliases.contains(alias.id.as_str()) =>
            {
                return;
            }
            Some(Frame::Attr(method)) => {
                let Some(Frame::CallFunc(call)) = frame(2) else {
                    return self.emit_value_row(at, pos, "+:*".to_string());
                };
                let call_index = self.stack.len().saturating_sub(3);
                let first = call.arguments.args.first();
                let key = |walker: &Self| first.and_then(|k| walker.literal_text(k, at.scope, 0));
                match method {
                    "keys" | "__contains__" => return,
                    "get" | "__getitem__" => {
                        let tracked = Tracked {
                            module: key(self),
                            member: Member::Module,
                        };
                        return self.follow_at(tracked, at, pos, call_index);
                    }
                    "values" | "items" => return self.follow_at(any, at, pos, call_index),
                    "update" | "__ior__" => self.dict_keys(call, at.scope),
                    "__setitem__" | "setdefault" => vec![key(self)],
                    // Limit 10: a removal publishes no value.
                    "pop" | "popitem" | "__delitem__" | "clear" => {
                        let operation = format!("`sys.modules.{method}()`");
                        return self.emit_limit(at, pos, 10, &operation, MODULES_REMOVED);
                    }
                    _ => vec![None],
                }
            }
            // pytest's `monkeypatch.setitem(sys.modules, KEY, v)` or `delitem`: KEY, also at
            // undo (the old value back, or the key deleted), when the link proves the fixture
            // pytest's own (`?monkeypatch`).
            // Limit 10: `monkeypatch.delitem` removes its key, and its undo restores it.
            Some(Frame::Arg(call, 0))
                if self.pytest_monkeypatch(call, at)
                    && callee_text(call) == "monkeypatch.delitem" =>
            {
                let operation = "`monkeypatch.delitem(sys.modules)`";
                return self.emit_limit(at, pos, 10, operation, MODULES_REMOVED);
            }
            Some(Frame::Arg(call, 0)) if self.patch_dict(call) => {
                let operation = "`patch.dict(sys.modules)` teardown";
                self.emit_limit(at, pos, 10, operation, MODULES_REMOVED);
                self.patch_dict_keys(call, at.scope)
            }
            Some(Frame::Arg(call, 0)) if self.pytest_monkeypatch(call, at) => {
                let key = (call.arguments.args.get(1))
                    .and_then(|key| self.literal_text(key, at.scope, 0));
                let row = match key {
                    Some(key) => self.keyed(format!("+{key}:*?monkeypatch")),
                    None => "+:*".to_string(),
                };
                return self.emit_value_row(at, pos, row);
            }
            _ => vec![None],
        };
        let names = self.key_names.borrow().clone();
        for key in keys {
            self.key_names.borrow_mut().clone_from(&names);
            let row = self.keyed(format!("+{}:*", key.unwrap_or_default()));
            self.emit_value_row(at, pos, row);
        }
    }

    /// `monkeypatch.setitem(...)` or `monkeypatch.delitem(...)` where `monkeypatch` is a
    /// parameter of the function the call sits in, bound by nothing else there: pytest's fixture
    /// when no file defines one of that name (the link's check).
    fn pytest_monkeypatch(&self, call: &ast::ExprCall, at: At) -> bool {
        if !matches!(
            callee_text(call).as_str(),
            "monkeypatch.setitem" | "monkeypatch.delitem"
        ) || has_star_arguments(call)
        {
            return false;
        }
        if at.scope < 0 {
            return false;
        }
        let DefNode::Func(function) = self.defs.entries[at.scope as usize].node else {
            return false;
        };
        let parameter = (function.parameters.iter()).any(|p| p.name().as_str() == "monkeypatch");
        parameter && !rebinds(&function.body, "monkeypatch", self.defs)
    }

    /// `unittest.mock.patch.dict(...)` (or the `mock` backport's), with no `*` argument.
    fn patch_dict(&self, call: &ast::ExprCall) -> bool {
        let full = self.resolve(&callee_text(call));
        matches!(
            full.as_deref(),
            Some("unittest.mock.patch.dict" | "mock.patch.dict")
        ) && !has_star_arguments(call)
    }

    /// The keys `patch.dict` on `sys.modules` stores (limit 10: its teardown, and `clear=True`,
    /// remove or restore entries, which publishes no new value): a dict display's keys
    /// (`values`, positional or by keyword) and the other keywords' names; any other value is
    /// any key.
    fn patch_dict_keys(&self, call: &ast::ExprCall, scope: i64) -> Vec<Option<String>> {
        let keyword = |name: &str| {
            (call.arguments.keywords.iter())
                .find(|keyword| keyword.arg.as_ref().is_some_and(|arg| arg.as_str() == name))
                .map(|keyword| &keyword.value)
        };
        let mut keys = match call.arguments.args.get(1).or_else(|| keyword("values")) {
            Some(values) => self.display_keys(values, scope),
            None => Vec::new(),
        };
        for keyword in &call.arguments.keywords {
            let name = keyword
                .arg
                .as_ref()
                .map(ruff_python_ast::Identifier::as_str);
            if !matches!(name, Some("values" | "clear")) {
                keys.push(name.map(str::to_string));
            }
        }
        keys
    }

    /// The import system (round 10's commit 3; round 11 keys it on the object, t30's brief and
    /// rulings A and C): the `!` rows a use writes. A visible change, replacement or handoff of a
    /// protected object (`protected`: the module `sys` or `builtins`, shared import machinery)
    /// redirects imports: `+:*` (every first-party name) and `^hooks`; a change of a builtin
    /// writes `^builtin:NAME` (the link voids the proofs that trust it). A package's `__path__`,
    /// by any spelling, writes `+MODULE:*` for the package and its descendants (`.` the file's own
    /// package, empty every package) and `^path`. A read is a bare statement, a test, iteration,
    /// `in`, `is`, a literal attribute or an item by a literal index (`protected_use`). Any use of
    /// `sys.addaudithook` or `pkgutil.iter_importer_modules` writes `^hooks`: either row voids
    /// every `pkgutil.iter_modules` read (`iter_modules_read`), whose change row is conditional
    /// (`?iter`).
    fn import_system(&self, expr: &'a Expr, at: At) -> Vec<String> {
        let any = || vec!["^hooks".to_string(), "+:*".to_string()];
        let named = |text: &str| {
            HOOKS.iter().any(|hook| text == format!("sys.{hook}"))
                || matches!(
                    text,
                    "builtins.__import__" | "importlib.invalidate_caches" | "sys.addaudithook"
                )
        };
        if let Some(rows) = self.path_spelled(expr, at) {
            return rows;
        }
        match expr {
            // `patch("sys.meta_path", ...)`, `monkeypatch.setattr("builtins.__import__", f)`.
            Expr::StringLiteral(text)
                if named(text.value.to_str())
                    && matches!(self.path.last(), Some(Frame::Arg(..) | Frame::Kw(..))) =>
            {
                return any();
            }
            // `patch("importlib.machinery.SourceFileLoader.get_data", f)`,
            // `patch("builtins.staticmethod", f)`: a store into what the target names.
            Expr::StringLiteral(text) => return self.patch_target(text.value.to_str(), at),
            Expr::Attribute(attribute) => {
                let attr = attribute.attr.as_str();
                if attr == "addaudithook" && self.is_sys(&attribute.value, at.scope) {
                    return vec!["^hooks".to_string()];
                }
                // Limit 11: `sys.path` changed in place (`sys.path.insert(0, p)`, `sys.path[0] =
                // p`); a store or a `+=` of the attribute is `object_rows`'.
                if attr == "path"
                    && attribute.ctx.is_load()
                    && self.is_sys(&attribute.value, at.scope)
                    && self.changes_in_place()
                {
                    let operation = self.in_place_operation("sys.path");
                    let mut rows = vec![format!("%limit-11\t{operation}\t{PATH_CHANGED}")];
                    rows.extend(self.protected_rows(expr, at));
                    return rows;
                }
                if attr == "iter_importer_modules" && self.pkgutil(&attribute.value) {
                    let mut rows = vec!["^hooks".to_string()];
                    rows.extend(self.protected_rows(expr, at));
                    return rows;
                }
                if attr == "__path__" {
                    let module = self.package_of(&attribute.value);
                    return self.path_use(expr, attribute.ctx, module, Some(&attribute.value), at);
                }
            }
            Expr::Name(name) => {
                let id = name.id.as_str();
                let hook = (self.bound.get(id)).is_some_and(|b| {
                    (b.module == "sys" && b.member == "addaudithook")
                        || (b.module == "pkgutil" && b.member == "iter_importer_modules")
                });
                if hook {
                    let mut rows = vec!["^hooks".to_string()];
                    rows.extend(self.protected_rows(expr, at));
                    return rows;
                }
                if id == "__path__" && !self.binds_name("__path__") {
                    return self.path_use(expr, name.ctx, Some(".".to_string()), None, at);
                }
            }
            _ => {}
        }
        self.protected_rows(expr, at)
    }

    /// A string a patch takes as its target (the first argument, or `target=`, of a call whose
    /// last name is `patch`, `setattr` or `delattr`): a store into what it names. Of `builtins`,
    /// the builtin it names (`builtin_rows`); of shared import machinery, every first-party name.
    fn patch_target(&self, text: &str, at: At) -> Vec<String> {
        let target = match self.path.last() {
            Some(Frame::Arg(call, 0) | Frame::Kw(call, Some("target"))) => {
                let callee = callee_text(call);
                matches!(
                    callee.rsplit('.').next(),
                    Some("patch" | "setattr" | "delattr")
                )
            }
            _ => false,
        };
        if !target {
            return Vec::new();
        }
        let Some((owner, name)) = text.rsplit_once('.') else {
            return Vec::new();
        };
        match object_of_origin(owner) {
            Some(Object::Builtins) => Self::builtin_rows(name, at),
            Some(Object::Machinery) => vec!["^hooks".to_string(), "+:*".to_string()],
            // `sys.modules` by a string is `emit_computed_value`'s; the hooks are `named` above.
            Some(Object::Sys) | None => Vec::new(),
        }
    }

    /// `__path__` named by a literal attribute string or a namespace key (round 11, family 2):
    /// `getattr(M, "__path__")` (read where the call is used, like `M.__path__`), `setattr`,
    /// `delattr`, `patch.object` or a `setattr` method with `"__path__"` (a change),
    /// `vars(M)["__path__"]`, `M.__dict__["__path__"]` (read or changed where the key is used),
    /// and `globals()["__path__"]` or module-level `vars()["__path__"]`, the file's own package.
    /// M is the package an import names, else any package. None for any other expression.
    fn path_spelled(&self, expr: &'a Expr, at: At) -> Option<Vec<String>> {
        let path_literal = |value: Option<&Expr>| matches!(value, Some(Expr::StringLiteral(s)) if s.value.to_str() == "__path__");
        match expr {
            Expr::Call(call) if path_literal(call.arguments.args.get(1)) => {
                let owner = call.arguments.args.first()?;
                let callee = callee_text(call);
                let last = callee.rsplit('.').next().unwrap_or_default();
                let module = self.package_of(owner);
                let bare = |name: &str| callee == name && !self.binds_name(name);
                if bare("getattr") {
                    return Some(self.path_use(expr, ExprContext::Load, module, Some(owner), at));
                }
                if bare("hasattr") {
                    return Some(Vec::new());
                }
                let patch = last == "object" && callee.contains("patch");
                if patch || matches!(last, "setattr" | "delattr") {
                    return Some(vec![
                        "^path".to_string(),
                        format!("+{}:*", module.unwrap_or_default()),
                    ]);
                }
                None
            }
            Expr::Subscript(subscript) if path_literal(Some(&subscript.slice)) => {
                let module = match &*subscript.value {
                    Expr::Call(call) => {
                        let callee = callee_text(call);
                        let bare = |name: &str| callee == name && !self.binds_name(name);
                        match call.arguments.args.first() {
                            Some(owner) if bare("vars") => self.package_of(owner),
                            None if bare("globals") || (bare("vars") && at.scope == -1) => {
                                Some(".".to_string())
                            }
                            _ => None,
                        }
                    }
                    Expr::Attribute(attribute) if attribute.attr.as_str() == "__dict__" => {
                        self.package_of(&attribute.value)
                    }
                    _ => None,
                };
                Some(self.path_use(expr, subscript.ctx, module, None, at))
            }
            _ => None,
        }
    }

    /// Whether the list being walked is changed in place where it sits: a method of it that
    /// changes a list (`PATH_CHANGERS`), or an item of it stored or deleted.
    fn changes_in_place(&self) -> bool {
        match self.path.last() {
            Some(Frame::Attr(method)) => PATH_CHANGERS.contains(method),
            Some(Frame::SubValue(subscript)) => !subscript.ctx.is_load(),
            _ => false,
        }
    }

    /// The rows a use of a protected object writes (`protected`, `protected_use`,
    /// `object_rows`); none when the expression is no protected object.
    fn protected_rows(&self, expr: &'a Expr, at: At) -> Vec<String> {
        let Some(protected) = self.protected(expr, at.scope) else {
            return Vec::new();
        };
        let used = self.protected_use(protected, expr, at);
        // An import entry point handed on (`addCleanup(importlib.reload, m)`) changes no shared
        // machinery: calling it is the item reading's rule 2, where a registration point does.
        let entry = protected.member.is_some_and(|m| ENTRY_POINTS.contains(&m));
        if entry && used == Use::Handed {
            return Vec::new();
        }
        self.object_rows(protected.object, used, at)
    }

    /// The body around `at` that importing the file does not run, when there is one (limit 9). A
    /// class body or a header inside the main block does not run on import either. Any other
    /// class body counts as import-time code.
    fn handed_in(&self, at: At) -> Option<HandedIn> {
        if at.scope >= 0 && !self.defs.is_class(at.scope) {
            return Some(HandedIn::Function);
        }
        at.main_block.then_some(HandedIn::MainBlock)
    }

    /// The rows a use of a protected object writes (t30's brief and rulings A and C): none for a
    /// read; of shared import machinery, a change or a handoff is every first-party name; of
    /// `sys`, a change of an import-system attribute (the hooks, `modules`, an unknown name) or a
    /// handoff is; of `builtins`, a change of a name is that builtin's (`builtin_rows`), and a
    /// handoff or an unknown name is every builtin and every first-party name.
    #[expect(
        clippy::match_same_arms,
        reason = "the arms go one object at a time, in the order the doc comment names them"
    )]
    fn object_rows(&self, object: Object, used: Use<'a>, at: At) -> Vec<String> {
        let any = || vec!["^hooks".to_string(), "+:*".to_string()];
        // Limit 9's round 9b sentence, widened to `sys` and `builtins` (round 11, droppable, the
        // owner's call): handed on in a function body or in the main block, the module is not
        // followed; a visible change of it still is.
        let handed_in = self.handed_in(at);
        match (object, used) {
            (_, Use::Read | Use::Inner) => Vec::new(),
            (Object::Sys | Object::Builtins, Use::Handed) if let Some(body) = handed_in => {
                let name = if object == Object::Sys {
                    "sys"
                } else {
                    "builtins"
                };
                let operation = self.handoff_operation(name);
                vec![format!(
                    "%limit-9\t{operation}\tthe module `{name}` {}",
                    body.what()
                )]
            }
            (Object::Machinery, _) => any(),
            // Limit 11: the reading keeps the repository layout whatever `sys.path` holds.
            (Object::Sys, Use::Changed(Some("path"))) => {
                vec![format!("%limit-11\t`sys.path` stored\t{PATH_CHANGED}")]
            }
            (Object::Sys, Use::Changed(Some(name)))
                if !HOOKS.contains(&name) && name != "modules" && !is_dunder(name) =>
            {
                Vec::new()
            }
            (Object::Sys, _) => any(),
            (Object::Builtins, Use::Changed(Some(name))) => Self::builtin_rows(name, at),
            (Object::Builtins, _) => {
                let mut rows = any();
                rows.push("^builtin:*".to_string());
                rows
            }
        }
    }

    /// A visible change of `builtins.NAME` (ruling C): `^builtin:NAME`, which voids every proof
    /// the link bases on the original (`staticmethod`, `classmethod`, `property`, a builtin
    /// default); every first-party name too for one the walker's own proofs trust
    /// (`TRUSTED_BUILTINS`) or a dunder, and the import system's rows for `__import__`.
    fn builtin_rows(name: &str, _at: At) -> Vec<String> {
        let mut rows = vec![format!("^builtin:{name}")];
        if name == "__import__" {
            rows.push("^hooks".to_string());
        }
        if name == "__import__" || TRUSTED_BUILTINS.contains(&name) || is_dunder(name) {
            rows.push("+:*".to_string());
        }
        rows
    }

    /// What protected object an expression may be (round 11, keyed on the object, not on a list
    /// of spellings): a name an import binds to one (`object_of_origin`), `__builtins__`, a name
    /// some binding binds to one (`protected_names`) or to a module value a literal names
    /// (`computed`); an attribute `sys` or `builtins` of a value that may be a module (`os.sys`,
    /// `importlib.sys`, `m.sys`); an attribute named `meta_path`, `path_hooks` or
    /// `path_importer_cache` on any receiver; a member or an item of shared import machinery;
    /// `sys.modules[KEY]` with a key that resolves, `__import__` or `import_module` of a literal;
    /// a finder the importer cache returns (`CACHED_FINDERS`); a branch of a conditional or a
    /// boolean operation, a walrus. Only loads count: a store's change is read where its value
    /// is used (`protected_use`).
    fn protected(&self, expr: &'a Expr, scope: i64) -> Option<Protected<'a>> {
        let object = |object| {
            Some(Protected {
                object,
                member: None,
            })
        };
        match expr {
            Expr::Name(name) if name.ctx.is_load() => {
                let id = name.id.as_str();
                if id == "__builtins__" {
                    return object(Object::Builtins);
                }
                // A function's parameter of the same name is not the import.
                let parameter = scope >= 0
                    && matches!(self.defs.entries[scope as usize].node,
                        DefNode::Func(f) if f.parameters.iter().any(|p| p.name().as_str() == id));
                if let Some(binding) = self.bound.get(id).filter(|_| !parameter)
                    && let Some(origin) = binding.origin()
                    && let Some(found) = object_of_origin(&origin)
                {
                    let member = (!binding.member.is_empty()).then_some(binding.member);
                    return Some(Protected {
                        object: found,
                        member,
                    });
                }
                if let Some(protected) = self.protected_names.get(id) {
                    return Some(*protected);
                }
                let tracked = [scope, -1]
                    .iter()
                    .find_map(|scope| self.computed.get(&(*scope, id)));
                match tracked {
                    Some(Tracked {
                        module: Some(module),
                        member: Member::Module,
                    }) => object_of_origin(module).and_then(object),
                    _ => None,
                }
            }
            Expr::Attribute(attribute) if attribute.ctx.is_load() => {
                self.protected_attribute(&attribute.value, attribute.attr.as_str(), scope)
            }
            Expr::Subscript(subscript) if subscript.ctx.is_load() => {
                let modules = self.is_modules(&subscript.value)
                    || self.is_sys_modules(&subscript.value, scope);
                if modules {
                    let key = self.literal_text(&subscript.slice, scope, 0)?;
                    return object_of_origin(&key).and_then(object);
                }
                let value = self.protected(&subscript.value, scope)?;
                (value.object == Object::Machinery).then_some(Protected {
                    object: Object::Machinery,
                    member: None,
                })
            }
            Expr::Call(call) => {
                let callee = callee_text(call);
                let last = callee.rsplit('.').next().unwrap_or_default();
                if matches!(last, "__import__" | "import_module")
                    && let Some(Expr::StringLiteral(module)) = call.arguments.args.first()
                {
                    return object_of_origin(module.value.to_str()).and_then(object);
                }
                if !self.binds_name("getattr")
                    && let (Some(attr), Some(value)) =
                        (getattr_literal(call), call.arguments.args.first())
                {
                    return self.protected_attribute(value, attr, scope);
                }
                let callee = self.protected(&call.func, scope)?;
                let finder = callee.object == Object::Machinery
                    && callee.member.is_some_and(|m| CACHED_FINDERS.contains(&m));
                finder.then_some(Protected {
                    object: Object::Machinery,
                    member: None,
                })
            }
            Expr::If(conditional) => self
                .protected(&conditional.body, scope)
                .or_else(|| self.protected(&conditional.orelse, scope)),
            Expr::BoolOp(boolean) => (boolean.values.iter()).find_map(|v| self.protected(v, scope)),
            Expr::Named(named) => self.protected(&named.value, scope),
            _ => None,
        }
    }

    /// What `VALUE.ATTR` may be (`protected`): `sys` or `builtins` of a value that may be a
    /// module; an import hook or the importer cache on any receiver; a member of shared import
    /// machinery.
    fn protected_attribute(
        &self,
        value: &'a Expr,
        attr: &'a str,
        scope: i64,
    ) -> Option<Protected<'a>> {
        let module = || {
            self.protected(value, scope).is_some()
                || dotted_name(value).is_some_and(|dotted| {
                    let head = dotted.split('.').next().unwrap_or_default();
                    self.bound.contains_key(head)
                        || self.computed.contains_key(&(scope, head))
                        || self.computed.contains_key(&(-1, head))
                })
        };
        let object = match attr {
            "sys" if module() => Object::Sys,
            "builtins" if module() => Object::Builtins,
            _ if HOOKS.contains(&attr) => Object::Machinery,
            // Package data and resources, not import state (`object_of_origin`).
            "metadata" | "resources" => return None,
            _ if self.protected(value, scope)?.object == Object::Machinery => Object::Machinery,
            _ => return None,
        };
        let member = (object == Object::Machinery).then_some(attr);
        Some(Protected { object, member })
    }

    /// Ruling A's spec lookup: a call of `find_spec` on shared machinery is a read when it is
    /// `importlib.util.find_spec` (one name, an import entry point read elsewhere), or a
    /// `PathFinder.find_spec(name, locations)` whose name is a string (a literal, an f-string, or
    /// a name bound only to those, to names or as a parameter) and whose locations are a
    /// package's search locations: `M.__path__`, `S.submodule_search_locations`, `None`, or a
    /// name bound only to those or a conditional of them, with no `*` or `**` argument.
    fn path_finder_lookup(&self, call: &'a ast::ExprCall, scope: i64) -> bool {
        fn search(expr: &Expr) -> bool {
            match expr {
                Expr::Attribute(a) => {
                    matches!(a.attr.as_str(), "__path__" | "submodule_search_locations")
                }
                Expr::NoneLiteral(_) => true,
                Expr::If(c) => search(&c.body) && search(&c.orelse),
                _ => false,
            }
        }
        if has_star_arguments(call) || !call.arguments.keywords.is_empty() {
            return false;
        }
        let head = callee_text(call);
        let full = self.resolve_quietly(&head);
        if full.as_deref() == Some("importlib.util.find_spec") {
            return call.arguments.args.len() <= 2;
        }
        let [name, locations] = &call.arguments.args[..] else {
            return false;
        };
        let body: &'a [Stmt] = match (scope >= 0).then(|| self.defs.entries[scope as usize].node) {
            Some(DefNode::Func(function)) => &function.body,
            _ => self.suite,
        };
        let bindings = |id: &str| {
            let mut found: Vec<&'a Expr> = Vec::new();
            let mut stack: Vec<&'a [Stmt]> = vec![body];
            while let Some(suite) = stack.pop() {
                for stmt in suite {
                    if let Stmt::Assign(assign) = stmt
                        && (assign.targets.iter())
                            .any(|t| matches!(t, Expr::Name(n) if n.id.as_str() == id))
                    {
                        found.push(&assign.value);
                    }
                    stack.extend(nested_bodies(stmt));
                }
            }
            found
        };
        let string = |expr: &'a Expr| match expr {
            Expr::StringLiteral(_) | Expr::FString(_) => true,
            Expr::Name(n) => bindings(n.id.as_str()).iter().all(|value| {
                matches!(
                    value,
                    Expr::StringLiteral(_) | Expr::FString(_) | Expr::Name(_)
                )
            }),
            _ => false,
        };
        let places = match locations {
            Expr::Name(n) => {
                let values = bindings(n.id.as_str());
                !values.is_empty() && values.iter().all(|value| search(value))
            }
            other => search(other),
        };
        string(name) && places
    }

    /// The full name a dotted name stands for through the import that binds its head, with no
    /// record of the reliance (`resolve` writes one): None when no import binds the head.
    fn resolve_quietly(&self, dotted: &str) -> Option<String> {
        let (head, rest) = match dotted.split_once('.') {
            Some((head, rest)) => (head, Some(rest)),
            None => (dotted, None),
        };
        let base = self.bound.get(head)?.origin()?;
        Some(match rest {
            Some(rest) => format!("{base}.{rest}"),
            None => base,
        })
    }

    /// Where a protected value goes (the expression being walked, `expr`), by its parent frame:
    /// - read: a literal attribute (a dunder but a plain one may be a namespace: handed), a call
    ///   of it that changes nothing, `getattr` or `hasattr` with a literal name, `isinstance`, a
    ///   statement, a test, iteration, a comparison, a base, a decorator, names bound to it (the
    ///   names are followed: `protected_names`);
    /// - inner: the expression around it is a protected value too (`sys.meta_path` of `sys`);
    /// - changed: an attribute or a key of it stored or deleted, `setattr`, `delattr`,
    ///   `patch.object` or a `setattr`/`delattr` method on it, a mutating or invalidating call of
    ///   a member of machinery (`MODULE_MUTATORS`, `MACHINERY_CHANGERS`);
    /// - handed: anything else (an argument, an element, a returned or yielded value, `vars`,
    ///   `getattr` with a computed name).
    #[expect(
        clippy::too_many_lines,
        reason = "one ordered pass whose steps share local state; a split is a redesign"
    )]
    fn protected_use(&self, protected: Protected<'a>, expr: &'a Expr, at: At) -> Use<'a> {
        let n = self.stack.len();
        let parent = n.checked_sub(2).map(|i| self.stack[i].0);
        let inner_or = |read: Use<'a>| match parent {
            Some(parent) if self.protected(parent, at.scope).is_some() => Use::Inner,
            _ => read,
        };
        let literal = |value: Option<&'a Expr>| match value {
            Some(Expr::StringLiteral(text)) => Some(text.value.to_str()),
            _ => None,
        };
        let Some(frame) = self.path.last() else {
            return Use::Read;
        };
        // The namespace of `sys` or `builtins` (`m.__dict__`, `vars(m)`) by a literal key: a
        // store or a deletion is that name's change, a load a read (ruling C: follow namespace
        // writes).
        let namespace = match *frame {
            Frame::Attr("__dict__") => true,
            Frame::Arg(call, 0) => {
                callee_text(call) == "vars"
                    && !self.binds_name("vars")
                    && call.arguments.args.len() == 1
            }
            _ => false,
        };
        if namespace && protected.object != Object::Machinery {
            let keyed = self.path.len().checked_sub(2).map(|i| self.path[i]);
            if let Some(Frame::SubValue(subscript)) = keyed
                && let Some(key) = literal(Some(&subscript.slice))
            {
                return if subscript.ctx.is_load() {
                    Use::Read
                } else {
                    Use::Changed(Some(key))
                };
            }
            return Use::Handed;
        }
        match *frame {
            Frame::Attr(attr) => match parent {
                Some(Expr::Attribute(outer)) if !outer.ctx.is_load() => Use::Changed(Some(attr)),
                _ if is_dunder(attr) && !PLAIN_DUNDERS.contains(&attr) => Use::Handed,
                _ => inner_or(Use::Read),
            },
            Frame::CallFunc(call) => {
                let member = protected.member.unwrap_or_default();
                let changes =
                    MODULE_MUTATORS.contains(&member) || MACHINERY_CHANGERS.contains(&member);
                if protected.object == Object::Machinery && changes {
                    return Use::Changed(Some(member));
                }
                if protected.object == Object::Machinery
                    && member == "find_spec"
                    && !self.path_finder_lookup(call, at.scope)
                {
                    return Use::Handed;
                }
                inner_or(Use::Read)
            }
            Frame::Arg(call, position) => {
                let callee = callee_text(call);
                let last = callee.rsplit('.').next().unwrap_or_default();
                let bare = |name: &str| callee == name && !self.binds_name(name);
                let second = call.arguments.args.get(1);
                if bare("isinstance") || bare("issubclass") {
                    return Use::Read;
                }
                if position != 0 {
                    return Use::Handed;
                }
                let patch = last == "object" && callee.contains("patch");
                if patch || matches!(last, "setattr" | "delattr") {
                    return Use::Changed(literal(second));
                }
                if bare("getattr") && getattr_literal(call).is_some() {
                    let attr = getattr_literal(call).unwrap_or_default();
                    if is_dunder(attr) && !PLAIN_DUNDERS.contains(&attr) {
                        return Use::Handed;
                    }
                    return inner_or(Use::Read);
                }
                if bare("hasattr") && literal(second).is_some_and(|name| !is_dunder(name)) {
                    return Use::Read;
                }
                Use::Handed
            }
            Frame::SubValue(subscript) if !subscript.ctx.is_load() => {
                Use::Changed(literal(Some(&subscript.slice)))
            }
            Frame::SubValue(_) => inner_or(Use::Read),
            Frame::Terminal(
                "expr" | "if-test" | "while-test" | "assert" | "for-iter" | "decorator",
            )
            | Frame::Step("ifexp:test" | "comp:if" | "comp:iter")
            | Frame::Op("unary:", "not")
            | Frame::Operand("cmp:", ..)
            | Frame::Base(_)
            | Frame::Walrus(_)
            | Frame::AnnAssignValue(Expr::Name(_)) => Use::Read,
            Frame::AssignValue(targets) if targets.iter().all(Expr::is_name_expr) => Use::Read,
            Frame::Step("ifexp:body" | "ifexp:else") | Frame::Op("bool:", _) => {
                inner_or(Use::Handed)
            }
            _ => {
                let _ = expr;
                Use::Handed
            }
        }
    }

    /// The rows a use of a package's `__path__` writes: none for a read; a conditional change for
    /// a `pkgutil.iter_modules` read (`iter_modules_read`); else `^path` and a change of the
    /// package (any module when no import names it).
    fn path_use(
        &self,
        expr: &'a Expr,
        ctx: ExprContext,
        module: Option<String>,
        owner: Option<&'a Expr>,
        at: At,
    ) -> Vec<String> {
        let module = module.unwrap_or_default();
        if self.import_read(ctx) {
            return Vec::new();
        }
        if ctx.is_load()
            && let Some(target) = self.iter_modules_read(expr, owner, at)
        {
            // A loop target bound at module level (`?iter=NAME`): the link checks that no
            // other file names it (condition 5 across files, round 11).
            let target = target.map(|name| format!("={name}")).unwrap_or_default();
            return vec![format!("+{module}:*?iter{target}")];
        }
        vec!["^path".to_string(), format!("+{module}:*")]
    }

    /// Whether the use of an import-system value being walked only reads it: a load that is a
    /// bare statement, a test, iteration, `in`/`not in` or `is`/`is not`, or an item by a
    /// literal index (a string of a path list).
    fn import_read(&self, ctx: ExprContext) -> bool {
        if !ctx.is_load() {
            return false;
        }
        match self.path.last() {
            Some(
                Frame::Terminal("expr" | "if-test" | "while-test" | "assert" | "for-iter")
                | Frame::Step("ifexp:test" | "comp:if" | "comp:iter")
                | Frame::Op("unary:", "not"),
            ) => true,
            Some(Frame::Operand("cmp:", _, Expr::Compare(compare))) => {
                compare.ops.iter().all(|op| {
                    matches!(
                        op,
                        ast::CmpOp::In | ast::CmpOp::NotIn | ast::CmpOp::Is | ast::CmpOp::IsNot
                    )
                })
            }
            Some(Frame::SubValue(subscript)) => {
                subscript.ctx.is_load() && index_literal(&subscript.slice)
            }
            _ => false,
        }
    }

    /// `pkgutil.iter_modules(P)` as a read of `P` (t30's ruling on the commit 3 stop), in this
    /// file; the link voids it when any first-party file changes a `__path__` or touches the
    /// hooks (conditions 2 and 3 across files):
    /// 1. the callee is `pkgutil.iter_modules` through an import nothing rebinds, with no `*` or
    ///    `**` argument and `prefix` only as a literal;
    /// 2. `P` is `M.__path__` read in the call, `M` the file's own package, a name (or chain)
    ///    an import binds, or a name bound once to `importlib.import_module(...)`;
    /// 4. the call is the direct iterable of a `for` statement or a comprehension;
    /// 5. each item is used only through `.name` and `.ispkg`, or unpacked into three plain names
    ///    whose first is never read (a later target of the same unpacking rebinds it), in every
    ///    scope of the file: a target bound at module level (a module-level loop, or one in a
    ///    function that declares it `global`) is read in the whole file, and returned (`Some`)
    ///    for the link to check that no other file names it and nothing hands the module out
    ///    (round 11, family 5). A loop in a class body is no read.
    ///
    /// None when the call is no read; `Some(None)` for a target local to its scope.
    #[expect(
        clippy::option_option,
        reason = "None is no read and `Some(None)` a local target, as the doc comment says"
    )]
    fn iter_modules_read(
        &self,
        path: &'a Expr,
        owner: Option<&'a Expr>,
        at: At,
    ) -> Option<Option<&'a str>> {
        let n = self.path.len();
        let (Some(Frame::Arg(call, 0)), Some(slot)) = (
            self.path.last().copied(),
            n.checked_sub(2).map(|i| self.path[i]),
        ) else {
            return None;
        };
        // 1.
        let head = callee_text(call);
        let head = head.split('.').next().unwrap_or_default();
        let callee = self.resolve(&callee_text(call)).as_deref() == Some("pkgutil.iter_modules")
            && self.bound.contains_key(head)
            && !self.others.contains_key(head);
        let prefix = |value: &Expr| value.is_string_literal_expr();
        let arguments = call.arguments.args.len() <= 2
            && call.arguments.args.get(1).is_none_or(prefix)
            && !has_star_arguments(call)
            && (call.arguments.keywords.iter()).all(|keyword| {
                keyword
                    .arg
                    .as_ref()
                    .is_some_and(|arg| arg.as_str() == "prefix")
                    && prefix(&keyword.value)
            })
            && call
                .arguments
                .args
                .first()
                .is_some_and(|first| std::ptr::eq(first, path));
        // 2.
        let package = match owner {
            None => true,
            Some(owner) => self.package_value(owner, at.scope),
        };
        if !(callee && arguments && package) {
            return None;
        }
        // 4. and 5.
        match slot {
            Frame::Terminal("for-iter") => {
                let f = self.for_stmt?;
                if !matches!(&*f.iter, Expr::Call(c) if std::ptr::eq(c, call)) {
                    return None;
                }
                let first = loop_target(&f.target)?;
                let module = match at.scope {
                    -1 => true,
                    scope if self.defs.is_class(scope) => return None,
                    scope => match self.defs.entries[scope as usize].node {
                        DefNode::Func(function) => declared_global(&function.body).contains(first),
                        DefNode::Class(_) => return None,
                    },
                };
                let region = if module {
                    ItemRegion::Scope(-1)
                } else {
                    ItemRegion::Scope(at.scope)
                };
                if !self.items_named(&f.target, region) {
                    return None;
                }
                Some(module.then_some(first))
            }
            Frame::Step("comp:iter") => {
                let comprehension = (self.stack.iter().rev()).find_map(|(expr, _)| {
                    let generators: &'a [ast::Comprehension] = match expr {
                        Expr::ListComp(c) => &c.generators,
                        Expr::SetComp(c) => &c.generators,
                        Expr::DictComp(c) => &c.generators,
                        Expr::Generator(c) => &c.generators,
                        _ => return None,
                    };
                    let generator = (generators.iter())
                        .find(|g| matches!(&g.iter, Expr::Call(c) if std::ptr::eq(c, call)))?;
                    Some((*expr, generator))
                });
                let read = comprehension.is_some_and(|(expr, generator)| {
                    self.items_named(&generator.target, ItemRegion::Expr(expr))
                });
                read.then_some(None)
            }
            _ => None,
        }
    }

    /// Condition 2's `M`: the file's own package, a name (or a chain) whose head an import
    /// binds, or a name bound once in the scope to `importlib.import_module(...)`.
    fn package_value(&self, owner: &'a Expr, scope: i64) -> bool {
        let Some(dotted) = dotted_name(owner) else {
            return false;
        };
        let head = dotted.split('.').next().unwrap_or_default();
        if self.bound.contains_key(head) && !self.others.contains_key(head) {
            return true;
        }
        if dotted.contains('.') {
            return false;
        }
        matches!(self.bound_once(scope, head), Some(Expr::Call(call))
            if callee_text(call).rsplit('.').next() == Some("import_module"))
    }

    /// Condition 5: the loop or comprehension target's uses in its region (`ItemRegion`).
    fn items_named(&self, target: &'a Expr, region: ItemRegion<'a>) -> bool {
        let (name, first) = match target {
            Expr::Name(name) => (name.id.as_str(), false),
            Expr::Tuple(tuple)
                if tuple.elts.len() == 3 && tuple.elts.iter().all(Expr::is_name_expr) =>
            {
                let names: Vec<&str> = (tuple.elts.iter())
                    .filter_map(|e| e.as_name_expr().map(|n| n.id.as_str()))
                    .collect();
                // A later target of the same unpacking rebinds the first: never read.
                if names[1..].contains(&names[0]) {
                    return true;
                }
                (names[0], true)
            }
            _ => return false,
        };
        let mut uses = ItemUses {
            name,
            unpacked: first,
            other: false,
        };
        match region {
            ItemRegion::Expr(expr) => uses.visit_expr(expr),
            ItemRegion::Scope(scope) => {
                let body: &'a [Stmt] =
                    match (scope >= 0).then(|| self.defs.entries[scope as usize].node) {
                        Some(DefNode::Func(f)) => &f.body,
                        Some(DefNode::Class(c)) => &c.body,
                        None => self.suite,
                    };
                uses.visit_body(body);
            }
        }
        !uses.other
    }

    /// Whether a name is the module `pkgutil` (an import of it).
    fn pkgutil(&self, expr: &Expr) -> bool {
        matches!(expr, Expr::Name(name) if (self.bound.get(name.id.as_str()))
            .is_some_and(|b| b.module == "pkgutil" && b.member.is_empty()))
    }

    /// The package a `__path__` belongs to: the module an import binds to the chain's head, with
    /// the attributes after it (`import products.a as m; m.__path__`: `products.a`). None when no
    /// import names it (any package).
    fn package_of(&self, value: &Expr) -> Option<String> {
        let dotted = dotted_name(value)?;
        let (head, rest) = dotted
            .split_once('.')
            .map_or((dotted.as_str(), ""), |(h, r)| (h, r));
        let binding = self.bound.get(head)?;
        let origin = binding.origin()?;
        Some(if rest.is_empty() {
            origin
        } else {
            format!("{origin}.{rest}")
        })
    }

    /// The keys `update` (or `|=`) stores: each key of a dict display that resolves
    /// (`literal_text`) and each keyword's name; None for any other key or argument.
    fn dict_keys(&self, call: &ast::ExprCall, scope: i64) -> Vec<Option<String>> {
        let mut keys = Vec::new();
        for argument in &call.arguments.args {
            keys.extend(self.display_keys(argument, scope));
        }
        for keyword in &call.arguments.keywords {
            keys.push(keyword.arg.as_ref().map(ToString::to_string));
        }
        keys
    }

    /// The keys a dict display names (`literal_text`; None for one that does not resolve or a
    /// `**` item), or None for any other value.
    fn display_keys(&self, value: &Expr, scope: i64) -> Vec<Option<String>> {
        let Expr::Dict(dict) = value else {
            return vec![None];
        };
        (dict.items.iter())
            .map(|item| (item.key.as_ref()).and_then(|key| self.literal_text(key, scope, 0)))
            .collect()
    }

    /// `sys.modules |= VALUE` (or any other augmented assignment to it): the keys a dict display
    /// stores, else any module.
    fn emit_modules_or(&mut self, a: &'a ast::StmtAugAssign, at: At) {
        if !self.wants(Kind::Escapes) || !self.is_sys_modules(&a.target, at.scope) {
            return;
        }
        self.key_names.borrow_mut().clear();
        let pos = self.lines.pos(a.target.range().start());
        let keys = if matches!(a.op, ast::Operator::BitOr) {
            self.display_keys(&a.value, at.scope)
        } else {
            vec![None]
        };
        let names = self.key_names.borrow().clone();
        for key in keys {
            self.key_names.borrow_mut().clone_from(&names);
            let row = self.keyed(format!("+{}:*", key.unwrap_or_default()));
            self.emit_value_row(at, pos, row);
        }
    }

    /// The value and the attribute an attribute read (`x.attr`, any context for `__self__`) or
    /// `getattr(x, "attr")` reads (family 3: the same thing).
    fn dunder_read(&self, expr: &'a Expr) -> Option<(&'a Expr, &'a str)> {
        match expr {
            Expr::Attribute(attribute)
                if attribute.ctx.is_load() || attribute.attr.as_str() == "__self__" =>
            {
                Some((&*attribute.value, attribute.attr.as_str()))
            }
            // `?`: a computed name, any attribute, of a value a name the file roots gives
            // (`rooted`; any other value's namespace is limit 9's).
            Expr::Call(call) if !self.binds_name("getattr") && computed_getattr_call(call) => {
                let value = call.arguments.args.first()?;
                self.rooted(value).then_some((value, "?"))
            }
            Expr::Call(call) if !self.binds_name("getattr") => {
                Some((call.arguments.args.first()?, getattr_literal(call)?))
            }
            _ => None,
        }
    }

    /// A `sys.modules` key row with the names its key was resolved through (`?=NAMES`, round 11,
    /// family 6: the proof consults every binding of them, `@` stores from every file too).
    fn keyed(&self, row: String) -> String {
        let mut names = std::mem::take(&mut *self.key_names.borrow_mut());
        // A key that resolves to nothing is every module already.
        if names.is_empty() || row.starts_with("+:") {
            return row;
        }
        names.sort();
        names.dedup();
        format!("{row}?={}", names.join(","))
    }

    /// The text a key names (round 9b, t30's ruling on the stop): a string literal; a name bound
    /// once in `scope` (the module, or a function's body), by an assignment of a text this
    /// resolves; or `spec.name`, `spec` bound once there to
    /// `importlib.util.spec_from_file_location(<key>, ...)` or `spec_from_loader(<key>, ...)`,
    /// whose name the standard library sets from that first argument.
    fn literal_text(&self, expr: &Expr, scope: i64, depth: usize) -> Option<String> {
        if depth > 8 {
            return None;
        }
        match expr {
            Expr::StringLiteral(literal) => Some(literal.value.to_str().to_string()),
            Expr::Name(name) => {
                let value = self.bound_once(scope, name.id.as_str())?;
                self.key_names.borrow_mut().push(name.id.to_string());
                self.literal_text(value, scope, depth + 1)
            }
            Expr::Attribute(attribute) if attribute.attr.as_str() == "name" => {
                let Expr::Name(spec) = &*attribute.value else {
                    return None;
                };
                self.key_names.borrow_mut().push(spec.id.to_string());
                let Expr::Call(call) = self.bound_once(scope, spec.id.as_str())? else {
                    return None;
                };
                let callee = callee_text(call);
                let last = callee.rsplit('.').next().unwrap_or_default();
                if !matches!(last, "spec_from_file_location" | "spec_from_loader") {
                    return None;
                }
                let before = attribute.range().start();
                if !self.spec_untouched(scope, spec.id.as_str(), call, before) {
                    return None;
                }
                self.literal_text(call.arguments.args.first()?, scope, depth + 1)
            }
            _ => None,
        }
    }

    /// The value of the one plain assignment that binds `id` in `scope` (the module, or a
    /// function's body outside the defs and classes it holds), when nothing else binds it there:
    /// no import, parameter, other statement or `global`. A function that binds it nowhere reads
    /// the module's.
    fn bound_once(&self, scope: i64, id: &str) -> Option<&'a Expr> {
        let body: &'a [Stmt] = if scope == -1 {
            if self.others.get(id) != Some(&1)
                || self.bound.contains_key(id)
                || self.namespace_writers
            {
                return None;
            }
            self.suite
        } else {
            let DefNode::Func(function) = self.defs.entries[scope as usize].node else {
                return None;
            };
            let parameter = function.parameters.iter().any(|p| p.name().as_str() == id);
            if parameter || declared_global(&function.body).contains(id) {
                return None;
            }
            &function.body
        };
        let mut found: Vec<&'a Stmt> = Vec::new();
        let mut stack: Vec<&'a [Stmt]> = vec![body];
        while let Some(suite) = stack.pop() {
            for stmt in suite {
                let mut names = Vec::new();
                statement_bindings(stmt, &mut names);
                if names.contains(&id) {
                    found.push(stmt);
                }
                stack.extend(nested_bodies(stmt));
            }
        }
        // A name the function does not bind reads the module's.
        if found.is_empty() && scope != -1 {
            return self.bound_once(-1, id);
        }
        match found.as_slice() {
            [Stmt::Assign(assign)] => match assign.targets.as_slice() {
                [Expr::Name(target)] if target.id.as_str() == id => Some(&assign.value),
                _ => None,
            },
            _ => None,
        }
    }

    /// Whether nothing may change the name of a spec bound once (`spec`, to `call`) before the
    /// `sys.modules` store that reads `spec.name` at `before` (family 2, t30's ruling (a)). Before
    /// the store in the scope's own statements, and anywhere in a nested def, lambda or class,
    /// every use of `spec` reads `.name`. A spec from `spec_from_file_location(<key>, <a .py
    /// path>)` with no keyword (no `loader=`, no `submodule_search_locations=`) gets the
    /// standard source loader, which renames nothing: `.loader` reads, `is None` tests and
    /// `importlib.util.module_from_spec(spec)` bound to a name count too, and that name (whose
    /// `__spec__` is the spec) has no use at all there. The uses are those of the function that
    /// binds `spec`, else of the whole file.
    fn spec_untouched(&self, scope: i64, id: &str, call: &ast::ExprCall, before: TextSize) -> bool {
        let body: &'a [Stmt] = if scope >= 0
            && let DefNode::Func(function) = self.defs.entries[scope as usize].node
            && rebinds(&function.body, id, self.defs)
        {
            &function.body
        } else {
            self.suite
        };
        let callee = callee_text(call);
        let source = callee.rsplit('.').next() == Some("spec_from_file_location")
            && call.arguments.args.len() == 2
            && call.arguments.keywords.is_empty()
            && self.source_path(&call.arguments.args[1], scope, 0);
        let mut uses = SpecUses {
            spec: id,
            source,
            before,
            modules: Vec::new(),
            nested: None,
            other: false,
        };
        if source {
            uses.modules = spec_modules(body, id);
        }
        uses.visit_body(body);
        !uses.other
    }

    /// Whether a path names a Python source file (a `.py` suffix): a string literal ending in
    /// `.py`, `x / "<name>.py"`, `x.with_name("<name>.py")`, `x.joinpath(..., "<name>.py")`,
    /// `os.path.join(..., "<name>.py")`, `Path(<such>)` or `str(<such>)`, or a name bound once
    /// to one of these (`bound_once`).
    fn source_path(&self, expr: &Expr, scope: i64, depth: usize) -> bool {
        if depth > 8 {
            return false;
        }
        let python = |expr: &Expr| matches!(expr, Expr::StringLiteral(literal) if literal.value.to_str().ends_with(".py"));
        match expr {
            Expr::StringLiteral(_) => python(expr),
            Expr::Name(name) => (self.bound_once(scope, name.id.as_str()))
                .is_some_and(|value| self.source_path(value, scope, depth + 1)),
            Expr::BinOp(binary) => matches!(binary.op, ast::Operator::Div) && python(&binary.right),
            Expr::Call(call) if call.arguments.keywords.is_empty() => {
                let callee = callee_text(call);
                let last = callee.rsplit('.').next().unwrap_or_default();
                let args = &call.arguments.args;
                match last {
                    "with_name" | "joinpath" | "join" => args.last().is_some_and(python),
                    "Path" | "PurePath" | "str" | "fspath" => {
                        matches!(args.as_ref(), [inner] if self.source_path(inner, scope, depth + 1))
                    }
                    _ => false,
                }
            }
            _ => false,
        }
    }

    /// Whether an expression's head is a name `emit_module_value` reads (an import, a module-level
    /// class or def, a builtin): what it reaches is named by that row.
    fn rooted(&self, expr: &Expr) -> bool {
        let mut head = expr;
        while let Expr::Attribute(inner) = head {
            head = &inner.value;
        }
        let Expr::Name(name) = head else {
            return false;
        };
        let id = name.id.as_str();
        let defined = (self.defs.entries.iter()).any(|entry| {
            entry.parent == -1
                && match entry.node {
                    DefNode::Func(f) => f.name.as_str() == id,
                    DefNode::Class(c) => c.name.as_str() == id,
                }
        });
        self.bound.contains_key(id)
            || defined
            || !(self.binds_name(id) || self.parameters.contains(id) || self.star_import)
    }

    /// Round 9b (t30's ruling on open point 1): a module value, followed through attribute and
    /// subscript reads, `getattr` and `vars` from the expression just walked (the top of
    /// `stack`), and judged where it goes (`module_use`). A change through it (a store, a `del`,
    /// `setattr`, a mutating method of a member, a namespace write) is a binding of that member in
    /// each first-party module it may be (`!+MODULE:NAME`; an empty module is any, `*` any
    /// member). A name bound to it keeps it (`computed`). Any other use hands it on: at module
    /// level, in a class body or a header, every read that may depend on the module is unread
    /// (`!+MODULE:*`); in a function body or the main block (`handed_in`) the reading does not
    /// follow the handoff (limit 9's sentence), and the file's own records fail closed (`!*`).
    fn follow(&mut self, tracked: Tracked, at: At, pos: (i64, i64)) {
        self.follow_at(tracked, at, pos, self.stack.len() - 1);
    }

    /// `follow` from the expression at `index` of `stack` (a call that gives the module).
    #[expect(
        clippy::too_many_lines,
        reason = "one ordered pass whose steps share local state; a split is a redesign"
    )]
    fn follow_at(&mut self, tracked: Tracked, at: At, pos: (i64, i64), mut index: usize) {
        let mut member = tracked.member.clone();
        let mut method: Option<&'a str> = None;
        while index > 0 {
            let child = self.stack[index].0;
            let read = self.read_attribute(index - 1).filter(|(_, load)| *load);
            let next = match self.stack[index - 1].0 {
                _ if let Some((attr, _)) = read => {
                    match member {
                        // A name or a path: no namespace.
                        Member::Module if PLAIN_DUNDERS.contains(&attr) => return,
                        Member::Module if attr == "__dict__" => Member::Namespace,
                        Member::Module if attr.starts_with("__") && attr.ends_with("__") => {
                            method = Some(attr);
                            Member::Unknown
                        }
                        Member::Module => Member::Name(attr.to_string()),
                        _ => {
                            method = Some(attr);
                            member.clone()
                        }
                    }
                }
                Expr::Subscript(s)
                    if std::ptr::eq(&raw const *s.value, child) && s.ctx.is_load() =>
                {
                    method = None;
                    match (&member, &*s.slice) {
                        (Member::Namespace, Expr::StringLiteral(key)) => {
                            Member::Name(key.value.to_str().to_string())
                        }
                        (Member::Module | Member::Namespace, _) => Member::Unknown,
                        _ => member.clone(),
                    }
                }
                // `hasattr(m, "NAME")`: a truth value, a read of that member.
                Expr::Call(call)
                    if call
                        .arguments
                        .args
                        .first()
                        .is_some_and(|a| std::ptr::eq(a, child))
                        && callee_text(call) == "hasattr"
                        && !self.binds_name("hasattr")
                        && matches!(call.arguments.args.get(1), Some(Expr::StringLiteral(name))
                            if !(name.value.to_str().starts_with("__")
                                && name.value.to_str().ends_with("__"))) =>
                {
                    return;
                }
                Expr::Call(call)
                    if call
                        .arguments
                        .args
                        .first()
                        .is_some_and(|a| std::ptr::eq(a, child))
                        && matches!(callee_text(call).as_str(), "getattr" | "vars")
                        && !self.binds_name(&callee_text(call)) =>
                {
                    method = None;
                    match (
                        &member,
                        callee_text(call).as_str(),
                        call.arguments.args.get(1),
                    ) {
                        (Member::Module, "vars", _) => Member::Namespace,
                        (Member::Module | Member::Namespace, _, _) => Member::Unknown,
                        _ => member.clone(),
                    }
                }
                _ => break,
            };
            member = next;
            index -= 1;
        }
        let frames = &self.path[..self.stack[index].1];
        let parent = index.checked_sub(1).map(|i| self.stack[i].0);
        let module = tracked.module.clone().unwrap_or_default();
        let changed = |member: &Member| match member {
            Member::Name(name) => format!("+{module}:{name}"),
            _ => format!("+{module}:*"),
        };
        // `modules` of a value that may be `sys`: `sys.modules` itself, which the module `sys`
        // reaches through `is_sys_modules`; of any module, any use but a read may write it.
        let modules = member == Member::Name("modules".to_string());
        if modules && tracked.module.as_deref() == Some("sys") {
            return;
        }
        let used = self.module_use(frames, parent, &member, method);
        let handed_in = self.handed_in(at);
        if modules && tracked.module.is_none() && !matches!(used, ModuleUse::Read) {
            return self.emit_value_row(at, pos, "+:*".to_string());
        }
        match used {
            ModuleUse::Read => {}
            ModuleUse::Alias(names) => {
                for name in names {
                    let kept = Tracked {
                        module: tracked.module.clone(),
                        member: member.clone(),
                    };
                    self.computed.insert((at.scope, name), kept);
                }
            }
            ModuleUse::Changed(changed_member) => {
                let row = changed(&changed_member);
                self.emit_value_row(at, pos, row);
            }
            // A module a literal or a name proves is no computed value: outside a function only
            // a change counts.
            ModuleUse::Handed
                if tracked.module.is_some() && !matches!(handed_in, Some(HandedIn::Function)) => {}
            ModuleUse::Handed if let Some(body) = handed_in => {
                let operation = self.handoff_operation("a computed module");
                let what = format!("a module value computed from a name, {}", body.what());
                self.emit_limit(at, pos, 9, &operation, &what);
                self.emit_value_row(at, pos, "*".to_string());
            }
            ModuleUse::Handed => self.emit_value_row(at, pos, "+:*".to_string()),
        }
    }

    /// Where a module value, or a member read from it, goes (its frames, innermost last, and the
    /// expression around it): read (a call of it, a test, a statement, `is`), bound to names, a
    /// change of a member (the member it is, or the attribute or key a store, `del`, `setattr`
    /// or `delattr` names on the module; a mutating method of a member; any member of a
    /// namespace), or handed on.
    fn module_use(
        &self,
        frames: &[Frame<'a>],
        parent: Option<&'a Expr>,
        member: &Member,
        method: Option<&str>,
    ) -> ModuleUse<'a> {
        let up = |k: usize| frames.len().checked_sub(k).map(|i| frames[i]);
        let Some(first) = up(1) else {
            return ModuleUse::Read;
        };
        // The member a store or `setattr` names: a literal attribute of the module, a literal key
        // of its namespace, or the member the value is.
        let named = |text: Option<&Expr>, namespace: bool| match (member, text) {
            (Member::Module, Some(Expr::StringLiteral(key))) if !namespace => {
                Member::Name(key.value.to_str().to_string())
            }
            (Member::Namespace, Some(Expr::StringLiteral(key))) if namespace => {
                Member::Name(key.value.to_str().to_string())
            }
            (Member::Module | Member::Namespace, _) => Member::Unknown,
            (other, _) => other.clone(),
        };
        match first {
            Frame::CallFunc(_) => match (method, member) {
                (Some(name), Member::Namespace) if MODULE_MUTATORS.contains(&name) => {
                    ModuleUse::Changed(Member::Unknown)
                }
                (Some(name), _) if MODULE_MUTATORS.contains(&name) => {
                    ModuleUse::Changed(member.clone())
                }
                (Some(_), Member::Unknown | Member::Namespace) => ModuleUse::Handed,
                _ => ModuleUse::Read,
            },
            Frame::Attr(attr) => match parent {
                Some(Expr::Attribute(a)) if !a.ctx.is_load() => ModuleUse::Changed(match member {
                    Member::Module => Member::Name(attr.to_string()),
                    Member::Namespace => Member::Unknown,
                    other => other.clone(),
                }),
                _ => ModuleUse::Handed,
            },
            Frame::SubValue(subscript) if !subscript.ctx.is_load() => {
                ModuleUse::Changed(named(Some(&subscript.slice), true))
            }
            Frame::Arg(call, 0)
                if matches!(callee_text(call).as_str(), "setattr" | "delattr")
                    && !self.binds_name(&callee_text(call)) =>
            {
                ModuleUse::Changed(named(call.arguments.args.get(1), false))
            }
            Frame::AssignValue(targets) => {
                let names: Option<Vec<&'a str>> = (targets.iter())
                    .map(|target| target.as_name_expr().map(|name| name.id.as_str()))
                    .collect();
                names.map_or(ModuleUse::Handed, ModuleUse::Alias)
            }
            Frame::AnnAssignValue(Expr::Name(name)) => ModuleUse::Alias(vec![name.id.as_str()]),
            Frame::Terminal("expr" | "if-test" | "while-test" | "assert")
            | Frame::Step("ifexp:test" | "comp:if")
            | Frame::Op("unary:", "not") => ModuleUse::Read,
            Frame::Operand("cmp:", _, Expr::Compare(compare))
                if (compare.ops.iter())
                    .all(|op| matches!(op, ast::CmpOp::Is | ast::CmpOp::IsNot)) =>
            {
                ModuleUse::Read
            }
            _ => ModuleUse::Handed,
        }
    }

    /// Where a value that may be a module, a class or a function sits, when that place is not
    /// accounted (None when it is): an attribute read is followed, so this is the place of the
    /// whole chain. Accounted: a call of it, a base, a decorator, an annotation, a test, a
    /// statement, `is`, an argument of `isinstance` or `issubclass` (a builtin the file does
    /// not bind). A record constructor's argument (`@CALLEE`) and a dataclass default
    /// (`#default`) are accounted for a class only: the link decides.
    fn accounted(&self, frames: &[Frame<'a>], at: At) -> Option<String> {
        let up = |k: usize| frames.len().checked_sub(k).map(|i| frames[i]);
        let annotation = frames.iter().any(|frame| {
            matches!(
                frame,
                Frame::Terminal("annotation" | "returns") | Frame::ParamAnn(_)
            )
        });
        if annotation {
            return None;
        }
        let checks = |call: &ast::ExprCall| {
            let callee = callee_text(call);
            matches!(callee.as_str(), "isinstance" | "issubclass")
                && !self.binds_name(&callee)
                && !self.bound.contains_key(callee.as_str())
                && !self.star_import
        };
        let first = up(1)?;
        match first {
            // A base (family 5): a class statement's subclass reaches the class through `super()`
            // and attribute lookup, so the link takes the class as touched (`#base`).
            Frame::Base(_) => Some("#base".to_string()),
            Frame::CallFunc(_)
            | Frame::Terminal("decorator" | "expr" | "if-test" | "while-test" | "assert")
            | Frame::Step("ifexp:test" | "comp:if")
            | Frame::Op("unary:", "not") => None,
            Frame::Operand("cmp:", _, Expr::Compare(compare))
                if (compare.ops.iter())
                    .all(|op| matches!(op, ast::CmpOp::Is | ast::CmpOp::IsNot)) =>
            {
                None
            }
            Frame::Arg(call, _) if checks(call) => None,
            Frame::Step("elt:tuple") if matches!(up(2), Some(Frame::Arg(call, 1)) if checks(call)) => {
                None
            }
            Frame::Arg(call, _) | Frame::Kw(call, Some(_))
                if !has_star_arguments(call) && self.record_callee(&callee_text(call)) =>
            {
                Some(format!("@{}", callee_text(call)))
            }
            Frame::AssignValue([Expr::Name(_)]) | Frame::AnnAssignValue(Expr::Name(_))
                if self.dataclass_body(at.scope) =>
            {
                Some("#default".to_string())
            }
            _ => Some(String::new()),
        }
    }

    /// Whether `scope` is the body of a class decorated `dataclass` (by any spelling, with any
    /// arguments).
    fn dataclass_body(&self, scope: i64) -> bool {
        if !self.defs.is_class(scope) {
            return false;
        }
        let DefNode::Class(class) = self.defs.entries[scope as usize].node else {
            return false;
        };
        class.decorator_list.iter().any(|decorator| {
            let callee = match &decorator.expression {
                Expr::Call(call) => &*call.func,
                expr => expr,
            };
            dotted_name(callee).is_some_and(|name| name.rsplit('.').next() == Some("dataclass"))
        })
    }

    /// Whether the attribute chain read from the expression at `stack[index]` outward reaches a
    /// namespace: `__dict__`, `__globals__` or `__self__`.
    fn reaches_namespace(&self, mut index: usize) -> bool {
        loop {
            let Some((attr, _)) = self.read_attribute(index) else {
                return false;
            };
            if matches!(attr, "__dict__" | "__globals__" | "__self__") {
                return true;
            }
            let Some(outer) = index.checked_sub(1) else {
                return false;
            };
            index = outer;
        }
    }

    /// The attribute the expression at `index` of `stack` reads from the one above it in
    /// `stack`: `x.attr` (and whether it loads), or `getattr(x, "attr")` (a builtin the file
    /// does not bind), which is exactly `x.attr` (family 3).
    fn read_attribute(&self, index: usize) -> Option<(&'a str, bool)> {
        let child = self.stack.get(index + 1)?.0;
        match self.stack.get(index)?.0 {
            Expr::Attribute(attribute) => Some((attribute.attr.as_str(), attribute.ctx.is_load())),
            Expr::Call(call)
                if !self.binds_name("getattr")
                    && call
                        .arguments
                        .args
                        .first()
                        .is_some_and(|f| std::ptr::eq(f, child)) =>
            {
                getattr_literal(call).map(|attr| (attr, true))
            }
            _ => None,
        }
    }

    /// Whether the expression at `index` of `stack` is `getattr(x, NAME)` of the one above it
    /// with a NAME no literal gives (family 3): it may read any attribute, `__globals__` too.
    fn computed_getattr(&self, index: usize) -> bool {
        let (Some((child, _)), Some((Expr::Call(call), _))) =
            (self.stack.get(index + 1), self.stack.get(index))
        else {
            return false;
        };
        computed_getattr_call(call)
            && !self.binds_name("getattr")
            && call
                .arguments
                .args
                .first()
                .is_some_and(|f| std::ptr::eq(f, *child))
    }

    /// One `!` row, once per text and scope in the file. A change of a module (`+`) is written once
    /// per line too, because the report counts the lines that leave every module unread.
    fn emit_value_row(&mut self, at: At, pos: (i64, i64), text: String) {
        let line = if text.starts_with('+') { pos.0 } else { 0 };
        if !self.values_seen.insert((at.scope, text.clone(), line)) {
            return;
        }
        self.out.escapes.push(Tag {
            site: at.site(pos),
            name: format!("!{text}"),
        });
    }

    /// A site where a written limit of the reading applies (t30, Nov 24; the second opinion's
    /// shape): `%limit-N:DEF\tOPERATION\tWHAT`, DEF the enclosing def's qualified name (empty at
    /// module level), OPERATION the normalized operation (the same for every spelling of it),
    /// WHAT one sentence on what is not followed. No rule reads it; the run lists it
    /// (`limit_sites`). Neither part names the line, so a site that only moves keeps its text.
    fn emit_limit(&mut self, at: At, pos: (i64, i64), limit: u8, operation: &str, what: &str) {
        if !self.wants(Kind::Escapes) {
            return;
        }
        let name = self.limit_row(at, &format!("limit-{limit}\t{operation}\t{what}"));
        self.out.escapes.push(Tag {
            site: at.site(pos),
            name,
        });
    }

    /// The row of a limit site given as `limit-N\tOPERATION\tWHAT` (`emit_limit`).
    fn limit_row(&self, at: At, site: &str) -> String {
        let (limit, rest) = site.split_once('\t').unwrap_or((site, ""));
        format!("%{limit}:{}\t{rest}", self.scope_name(at.scope))
    }

    /// The qualified name of a scope (`Cls.method`); empty at module level.
    fn scope_name(&self, scope: i64) -> String {
        let mut names = Vec::new();
        let mut at = scope;
        while at >= 0 {
            let entry = &self.defs.entries[at as usize];
            names.push(match entry.node {
                DefNode::Func(f) => f.name.as_str(),
                DefNode::Class(c) => c.name.as_str(),
            });
            at = entry.parent;
        }
        names.reverse();
        names.join(".")
    }

    /// A callee's name for a limit site's operation: through the file's import of its first part
    /// (`b.getattr` with `import builtins as b` is `builtins.getattr`), else as written.
    fn call_name(&self, call: &ast::ExprCall) -> String {
        let text = callee_text(call);
        let (head, rest) = match text.split_once('.') {
            Some((head, rest)) => (head, Some(rest)),
            None => (text.as_str(), None),
        };
        match (
            self.bound.get(head).and_then(super::defs::Binding::origin),
            rest,
        ) {
            (Some(base), Some(rest)) => format!("{base}.{rest}"),
            (Some(base), None) => base,
            (None, _) => text.clone(),
        }
    }

    /// The operation of a handoff of `object` where the walk is: to which call and slot, or a
    /// return (limit 9's sites).
    fn handoff_operation(&self, object: &str) -> String {
        match self.path.last() {
            Some(Frame::Arg(call, index)) => {
                format!(
                    "`{object}` to `{}()` argument {index}",
                    self.call_name(call)
                )
            }
            Some(Frame::Kw(call, name)) => {
                format!(
                    "`{object}` to `{}({}=)`",
                    self.call_name(call),
                    name.unwrap_or("**")
                )
            }
            Some(Frame::Terminal("return")) => format!("return `{object}`"),
            _ => format!("`{object}` handed on"),
        }
    }

    /// The operation of an in-place change of the list being walked (`changes_in_place`).
    fn in_place_operation(&self, list: &str) -> String {
        match self.path.last() {
            Some(Frame::Attr(method)) => format!("`{list}.{method}()`"),
            _ => format!("`{list}[...]` stored"),
        }
    }

    // ---- emitters -------------------------------------------------------------------------

    /// A `computed` row for a module named by `value` at `pos`, when it is no string literal and
    /// no element of a literal of string literals.
    fn emit_computed(
        &mut self,
        value: Option<&'a Expr>,
        form: &'static str,
        at: At,
        pos: (i64, i64),
    ) {
        if value.is_some_and(Expr::is_string_literal_expr) {
            return;
        }
        let sequence = match value {
            Some(value) => self.sequence_of(value, at.scope),
            None => Some(String::new()),
        };
        if let Some(sequence) = sequence {
            self.out.computed.push(Computed {
                site: at.site(pos),
                form,
                sequence,
            });
        }
    }

    /// The frame call (`FRAME_CALLS`) a callee names through the file's imports, if any. It reads
    /// the import binding only, so it relies on no name (`resolve` would).
    fn frame_call(&self, callee: &str) -> Option<&'static str> {
        let (head, rest) = match callee.split_once('.') {
            Some((head, rest)) => (head, Some(rest)),
            None => (callee, None),
        };
        let base = self.bound.get(head)?.origin()?;
        let full = match rest {
            Some(rest) => format!("{base}.{rest}"),
            None => base,
        };
        FRAME_CALLS.iter().copied().find(|name| *name == full)
    }

    fn emit_call(&mut self, call: &'a ast::ExprCall, at: At) {
        let (want_callees, want_calls) = (self.wants(Kind::Callees), self.wants(Kind::Calls));
        let want_computed = self.wants(Kind::Computed);
        let want_escapes = self.wants(Kind::Escapes);
        if !want_callees && !want_calls && !want_computed && !want_escapes {
            return;
        }
        let callee = callee_text(call);
        let (l, c) = self.lines.pos(call.range().start());
        if want_computed || want_escapes {
            self.emit_namespace_call(call, &callee, at, (l, c));
            self.emit_entry_call(call, at, (l, c));
        }
        if let Some(full) = self.frame_call(&callee) {
            self.emit_limit(at, (l, c), 9, &format!("`{full}()`"), FRAME_REACHED);
        }
        if callee.contains('.') && callee.ends_with(".syspath_prepend") {
            self.emit_limit(at, (l, c), 11, "`syspath_prepend()`", PATH_CHANGED);
        }
        if want_callees {
            let key = TextKey {
                scope: at.scope,
                header: at.header,
                text: callee.clone(),
            };
            count(&mut self.out.callees, key, l, c);
        }
        let last = callee.rsplit('.').next().unwrap_or("");
        let hook = self.config.is_hook(last)
            || (!callee.contains('.')
                && self
                    .bound
                    .get(callee.as_str())
                    .is_some_and(|binding| binding.hook_alias));
        // A loader reached through an import alias (`from importlib import import_module as
        // load`) is the loader.
        let aliased = !self.config.watch_aliased.is_empty()
            && (self.resolve(&callee))
                .is_some_and(|full| self.config.watch_aliased.contains(&full));
        let watched = self.config.is_watched_callee(last) || aliased;
        if watched && want_computed {
            self.emit_computed(module_argument(call), "call", at, (l, c));
        }
        if !want_calls || !(watched || hook) {
            return;
        }
        let mut args = self.enc.shallow_args(call, self.src, hook);
        if let (Some(Value::Opaque(opaque)), Some(first)) =
            (args.first_mut(), call.arguments.args.first())
        {
            opaque.h = literal_head(first);
            opaque.p = self.fstring_pieces(first, at.scope);
            opaque.b = branch_chains(first);
        }
        let read = if watched {
            self.call_read(call, at.scope)
        } else {
            CallRead::default()
        };
        let row = WatchedCall {
            site: at.site((l, c)),
            args,
            kws: self.enc.shallow_keywords(call, self.src, hook),
            callee,
            read,
        };
        let rows = self.loop_rows(row, at.scope);
        self.out.calls.extend(rows);
    }

    /// What the walk reads of a loader call beyond its arguments (`CallRead`):
    /// - the lookup its first argument is built from, in a module-level `__getattr__`, not in a
    ///   lambda or a comprehension, in a file with no code that may bind a module-level name
    ///   with no assignment (`lookups::lookup_read`);
    /// - whether its package argument (the second, or `package=`) is `__name__` read at module
    ///   level: no scope, loop or comprehension around the call binds it, and no scope declares
    ///   it `global`.
    /// - the shape of its one argument in a function, not in a lambda or a comprehension, when
    ///   the function hands it a value it was handed (`members::member_shape`).
    fn call_read(&self, call: &'a ast::ExprCall, scope: i64) -> CallRead {
        let mut read = CallRead::default();
        let package = call.arguments.args.get(1).or_else(|| {
            let keywords = call.arguments.keywords.iter();
            (keywords.filter(|k| {
                k.arg
                    .as_ref()
                    .is_some_and(|name| name.as_str() == "package")
            }))
            .map(|k| &k.value)
            .next()
        });
        if let Some(Expr::Name(package)) = package
            && package.id.as_str() == "__name__"
            && !self.sequences.declared_global("__name__")
            && !self.elements.iter().any(|e| e.variable == "__name__")
        {
            let local = (self.defs.ancestry(scope).into_iter())
                .filter(|at| *at >= 0)
                .enumerate()
                .any(|(i, at)| {
                    (i == 0 || !self.defs.is_class(at)) && self.binds_locally(at, "__name__")
                });
            read.n = !local;
        }
        if scope >= 0
            && !self.deferred()
            && let DefNode::Func(function) = self.defs.entries[scope as usize].node
        {
            read.r = member_shape(function, call, self.defs);
        }
        if scope < 0 || self.deferred() || self.namespace_writers {
            return read;
        }
        let entry = &self.defs.entries[scope as usize];
        if let (DefNode::Func(function), -1, Some(argument)) =
            (entry.node, entry.parent, module_argument(call))
            && function.name.as_str() == "__getattr__"
        {
            read.l = lookup_read(function, argument, self.suite, self.defs);
        }
        read
    }

    /// A call that reaches the module's names or loads code the link cannot read:
    /// - `globals()`, and `locals()` or `vars()` with no argument, at module level or in a class
    ///   body: the `*` escape;
    /// - `exec` and `eval`, anywhere: the `*` escape and a `computed` row (`use`);
    /// - `importlib.reload(alias)` of a module an import binds, as a statement: a `computed` row
    ///   (`reload`) that names the alias, so the link reads it as a read of that module.
    fn emit_namespace_call(
        &mut self,
        call: &'a ast::ExprCall,
        callee: &str,
        at: At,
        pos: (i64, i64),
    ) {
        let Some(full) = self.resolve(callee) else {
            return;
        };
        let bare = call.arguments.args.is_empty() && call.arguments.keywords.is_empty();
        let namespace = self.emits_assign(at.scope);
        match full.as_str() {
            "builtins.globals" if namespace => self.emit_everything(pos),
            "builtins.locals" | "builtins.vars" if namespace && bare => self.emit_everything(pos),
            "builtins.exec" | "builtins.eval" => {
                self.emit_everything(pos);
                let name = full.trim_start_matches("builtins.").to_string();
                self.push_computed(at, pos, "use", name);
            }
            "importlib.reload" => {
                // The reloaded module is the alias's own; a result read further (`.WORKFLOWS`)
                // names nothing the link reads.
                let statement = matches!(self.path.last(), Some(Frame::Terminal("expr")));
                if let Some(Expr::Name(alias)) = call.arguments.args.first()
                    && self.bound.contains_key(alias.id.as_str())
                    && statement
                {
                    self.push_computed(at, pos, "reload", alias.id.to_string());
                }
            }
            _ => {}
        }
    }

    /// An `@` row for a store into what a dotted name reaches, from any scope: an attribute
    /// store or `del` (`m.name = v`), a write into its `__dict__` or `__globals__`
    /// (`m.__dict__["name"] = v`), `setattr` or `delattr` on it. The row names the dotted target
    /// and the attribute (`@m.name`; `@m.*` when the attribute is computed), and the link reads
    /// it as a binding of that name in the module or the class the dotted name resolves to,
    /// whichever file makes it. A head a function binds itself (`self`, a local) reaches no
    /// module.
    fn emit_store(&mut self, expr: &'a Expr, at: At) {
        if !self.wants(Kind::Escapes) {
            return;
        }
        let (base, attribute) = match expr {
            Expr::Attribute(a) if a.ctx != ExprContext::Load => (&*a.value, a.attr.to_string()),
            Expr::Subscript(s) if s.ctx != ExprContext::Load => {
                let Some((base, "__dict__" | "__globals__" | "?")) = self.dunder_read(&s.value)
                else {
                    return;
                };
                let key = match &*s.slice {
                    Expr::StringLiteral(key) => key.value.to_str().to_string(),
                    _ => "*".to_string(),
                };
                (base, key)
            }
            Expr::Call(call) => {
                if !matches!(callee_text(call).as_str(), "setattr" | "delattr") {
                    return;
                }
                let Some(target) = call.arguments.args.first() else {
                    return;
                };
                let key = match call.arguments.args.get(1) {
                    Some(Expr::StringLiteral(key)) => key.value.to_str().to_string(),
                    _ => "*".to_string(),
                };
                (target, key)
            }
            _ => return,
        };
        let Some(mut dotted) = dotted_name(base) else {
            // Family 6: a store into an object no dotted name gives (`type(x).attr = v`,
            // `f().attr = v`, `x[i].attr = v`) may store into any class (`@?`).
            let pos = self.lines.pos(expr.range().start());
            self.out.escapes.push(Tag {
                site: at.site(pos),
                name: format!("@?.{attribute}"),
            });
            return;
        };
        let head = dotted.split('.').next().unwrap_or_default().to_string();
        // A name assigned a name stands for the name it reaches (`_g = _f; _g.print = h`).
        if let Some(head_ref) = self.name_aliases.get(head.as_str()).copied()
            && let Aliased::To(target) = self.alias_target(head_ref, 0)
        {
            dotted = format!("{target}{}", &dotted[head.len()..]);
        }
        let head = dotted.split('.').next().unwrap_or_default();
        let local = (self.defs.ancestry(at.scope).into_iter())
            .filter(|scope| *scope >= 0 && !self.defs.is_class(*scope))
            .any(|scope| self.binds_locally(scope, head));
        if local {
            return;
        }
        let pos = self.lines.pos(expr.range().start());
        self.out.escapes.push(Tag {
            site: at.site(pos),
            name: format!("@{dotted}.{attribute}"),
        });
    }

    /// A `mentions` row for a mention name (`watch_mentions`) that stands anywhere but as a call's
    /// callee: an attribute of that name or a bare name, in any context, and a string literal
    /// or an f-string with no fields that is the name. The `calls` rows hold the calls that name
    /// it at the call site.
    fn emit_mention(&mut self, expr: &'a Expr, at: At) {
        if !self.wants(Kind::Mentions) || self.config.watch_mentions.is_empty() {
            return;
        }
        let called = matches!(self.path.last(), Some(Frame::CallFunc(_)));
        let fstring;
        let name = match expr {
            Expr::Attribute(attribute) if !called => attribute.attr.as_str(),
            Expr::Name(name) if !called => name.id.as_str(),
            Expr::StringLiteral(literal) => literal.value.to_str(),
            Expr::FString(f) => match fstring_text(f) {
                Some(text) => {
                    fstring = text;
                    fstring.as_str()
                }
                None => return,
            },
            _ => return,
        };
        if !self.config.is_mention(name) {
            return;
        }
        let pos = self.lines.pos(expr.range().start());
        self.out.mentions.push(Tag {
            site: at.site(pos),
            name: name.to_string(),
        });
    }

    /// A `computed` row at `pos`, when the configuration asks for them.
    fn push_computed(&mut self, at: At, pos: (i64, i64), form: &'static str, sequence: String) {
        if !self.wants(Kind::Computed) {
            return;
        }
        self.out.computed.push(Computed {
            site: at.site(pos),
            form,
            sequence,
        });
    }

    /// Module accesses the item reading cannot read, by what a load needs (the item reading's
    /// rules 1 to 3 in a registration point; elsewhere they reach the module's names):
    /// 1. `sys.modules` by any spelling (`is_modules`: an attribute named `modules` on any
    ///    receiver, a name imported as `modules`, an alias of either) read in a way that may give
    ///    a module: a `computed` row, as no edge names a key of it, and the `*` escape unless it
    ///    is a subscript by a string literal. A read that gives only names or a truth value loads
    ///    nothing (`modules_names_only`);
    /// 2. an import entry point (`ENTRY_POINTS`) read as a value: a `computed` row (`use`); a
    ///    call of one is `emit_entry_call`'s;
    /// 3. a module an `import` binds handed to anything but a literal, non-dunder attribute read
    ///    (`vars(importlib)`, `importlib.__dict__`, a call's argument): a `computed` row (`use`)
    ///    and `*`; `importlib.reload(alias)` as a statement reads the alias's module;
    ///
    /// Also `globals`, `locals` or `vars` read as a value, any use of `__builtins__`, `exec` or
    /// `eval` read as a value.
    fn emit_module_reads(&mut self, expr: &'a Expr, at: At) {
        if !self.wants_any(&[Kind::Computed, Kind::Escapes]) {
            return;
        }
        let pos = self.lines.pos(expr.range().start());
        if let Expr::Subscript(s) = expr
            && self.is_modules(&s.value)
        {
            let sequence = self.sequence_of(&s.slice, at.scope).unwrap_or_default();
            self.push_computed(at, pos, "sys.modules", sequence);
            if !s.slice.is_string_literal_expr() {
                self.emit_everything(pos);
            }
            return;
        }
        let in_subscript = matches!(self.path.last(), Some(Frame::SubValue(_)));
        if self.is_modules(expr) {
            // `sys.modules.get("<literal>")` names one module, as `sys.modules["<literal>"]`
            // does: `follow` reads what is done with it, and it reaches no name of this file
            // (round 11, item 13: a real repo's error module looks up a driver module so).
            if self.modules_get_literal() && !self.modules_names_only() {
                self.push_computed(at, pos, "sys.modules", String::new());
                return;
            }
            if !in_subscript && !self.modules_names_only() {
                self.push_computed(at, pos, "sys.modules", String::new());
                self.emit_everything(pos);
            }
            return;
        }
        let called = matches!(self.path.last(), Some(Frame::CallFunc(_)));
        if let Some(entry) = self.entry_point(expr)
            && !called
        {
            self.push_computed(at, pos, "use", entry);
            return;
        }
        let Expr::Name(name) = expr else {
            return;
        };
        if name.ctx != ExprContext::Load {
            return;
        }
        let id = name.id.as_str();
        if self.module_object(id) {
            let read = self.path.last().copied().and_then(attribute_of);
            if read.is_none_or(|attribute| attribute.starts_with("__")) && !self.reloaded() {
                let origin = self
                    .bound
                    .get(id)
                    .and_then(super::defs::Binding::origin)
                    .unwrap_or_default();
                self.push_computed(at, pos, "use", origin);
                self.emit_everything(pos);
            }
            return;
        }
        if id == "__builtins__" {
            self.push_computed(at, pos, "use", id.to_string());
            self.emit_everything(pos);
            return;
        }
        if called {
            return;
        }
        match self.resolve(id).as_deref() {
            Some("builtins.exec" | "builtins.eval") => {
                self.push_computed(at, pos, "use", id.to_string());
            }
            Some("builtins.globals" | "builtins.locals" | "builtins.vars") => {
                self.emit_everything(pos);
            }
            _ => {}
        }
    }

    /// Rule 2's call: a call of an import entry point (`ENTRY_POINTS`) on any receiver or
    /// through an import alias, that the configured loaders' reading does not take (their
    /// literal and list forms: `import_module`, `__import__`), and that is not `reload` of a
    /// module an import binds (a statement reads it; a result read further is a computed read
    /// of that module): a `computed` row (`use`), and the `*` escape unless every argument is a
    /// string literal.
    fn emit_entry_call(&mut self, call: &'a ast::ExprCall, at: At, pos: (i64, i64)) {
        let Some(entry) = self.entry_point(&call.func) else {
            return;
        };
        if self.config.is_watched_callee(&entry) {
            return;
        }
        let alias = matches!(call.arguments.args.first(), Some(Expr::Name(alias))
            if self.bound.contains_key(alias.id.as_str()));
        if entry == "reload" && alias {
            return;
        }
        let literal = (call.arguments.args.iter()).all(Expr::is_string_literal_expr)
            && (call.arguments.keywords.iter()).all(|k| k.value.is_string_literal_expr());
        self.push_computed(at, pos, "use", entry);
        if !literal {
            self.emit_everything(pos);
        }
    }

    /// The import entry point an expression names (`ENTRY_POINTS`): an attribute of that name
    /// on any receiver, a name an import binds to one (under any alias), or the builtin
    /// `__import__`.
    fn entry_point(&self, expr: &Expr) -> Option<String> {
        let last = match expr {
            Expr::Attribute(attribute) => attribute.attr.as_str(),
            Expr::Name(name) => {
                let id = name.id.as_str();
                match self.bound.get(id) {
                    Some(binding) if !binding.member.is_empty() => binding.member,
                    None if self.resolve(id).as_deref() == Some("builtins.__import__") => id,
                    _ => return None,
                }
            }
            _ => return None,
        };
        ENTRY_POINTS.contains(&last).then(|| last.to_string())
    }

    /// Whether a name is a module an `import` statement binds (`import m`, `import m as x`).
    fn module_object(&self, id: &str) -> bool {
        self.bound
            .get(id)
            .is_some_and(|binding| binding.member.is_empty() && !binding.module.is_empty())
    }

    /// Whether the node being walked is the alias `importlib.reload(alias)` reloads as a
    /// statement: a read of that module (`emit_namespace_call`).
    fn reloaded(&self) -> bool {
        let n = self.path.len();
        let Some(Frame::Arg(call, 0)) = self.path.last() else {
            return false;
        };
        let statement = n >= 2 && matches!(self.path[n - 2], Frame::Terminal("expr"));
        statement && self.resolve(&callee_text(call)).as_deref() == Some("importlib.reload")
    }

    /// Whether the node being walked is `sys.modules` read by `.get("<literal>")`: one or two
    /// arguments, the first a string literal, no keyword.
    fn modules_get_literal(&self) -> bool {
        let n = self.path.len();
        let (Some(Frame::Attr("get")), Some(Frame::CallFunc(call))) = (
            self.path.last().copied(),
            n.checked_sub(2).map(|i| self.path[i]),
        ) else {
            return false;
        };
        let args = &call.arguments.args;
        (1..=2).contains(&args.len())
            && call.arguments.keywords.is_empty()
            && args[0].is_string_literal_expr()
    }

    /// Whether a read of `sys.modules` (the node being walked) gives only names or a truth value:
    /// `in` or `not in` it, `len`, `bool` or a builtin copy of it (its keys), a test, iteration
    /// over its keys, `.keys()`, and `.get("literal")` compared with `None`.
    fn modules_names_only(&self) -> bool {
        let path = &self.path;
        let n = path.len();
        let frame = |back: usize| n.checked_sub(back).map(|i| path[i]);
        match frame(1) {
            Some(
                Frame::Operand("cmp:", "in" | "notin", _)
                | Frame::Terminal("if-test" | "while-test" | "assert" | "for-iter")
                | Frame::Step("comp:iter" | "comp:if" | "ifexp:test")
                | Frame::Op("unary:", "not"),
            ) => true,
            Some(Frame::Arg(call, 0)) => {
                call.arguments.args.len() == 1
                    && call.arguments.keywords.is_empty()
                    && matches!(
                        self.resolve(&callee_text(call)).as_deref(),
                        Some(
                            "builtins.len"
                                | "builtins.bool"
                                | "builtins.list"
                                | "builtins.tuple"
                                | "builtins.set"
                                | "builtins.frozenset"
                                | "builtins.sorted"
                        )
                    )
            }
            Some(Frame::Attr("keys")) => matches!(frame(2), Some(Frame::CallFunc(_))),
            Some(Frame::Attr("get")) => match (frame(2), frame(3)) {
                (Some(Frame::CallFunc(_)), Some(Frame::Operand("cmp:", _, Expr::Compare(c)))) => {
                    let presence =
                        (c.ops.iter()).all(|op| matches!(op, ast::CmpOp::Is | ast::CmpOp::IsNot));
                    let none = c.operands.iter().any(Expr::is_none_literal_expr);
                    let literal = c.operands.iter().any(|operand| {
                        matches!(operand, Expr::Call(call)
                            if call.arguments.keywords.is_empty()
                                && matches!(call.arguments.args.as_ref(), [Expr::StringLiteral(_)]))
                    });
                    presence && none && literal
                }
                _ => false,
            },
            _ => false,
        }
    }

    /// Whether an expression is `sys.modules` (family 2, keyed on the object in round 11):
    /// `modules` read from a value that may be the module `sys` (`is_sys`, `os.sys` and
    /// `sys.modules["sys"]` among them), a name `from sys import modules` binds, a module-level
    /// alias the inventory resolves to one of these; and `"modules"` as a literal attribute string
    /// or namespace key (`getattr(x, "modules")`, `vars(x)["modules"]`, `x.__dict__["modules"]`)
    /// on any receiver the walker does not know to be a first-party module, class or def
    /// (`first_party_value`).
    fn is_sys_modules(&self, expr: &'a Expr, scope: i64) -> bool {
        let unknown = |value: &'a Expr| self.is_sys(value, scope) || !self.first_party_value(value);
        match expr {
            Expr::Attribute(attribute) => {
                attribute.attr.as_str() == "modules" && self.is_sys(&attribute.value, scope)
            }
            Expr::Name(name) => {
                let id = name.id.as_str();
                self.sys_aliases.contains(id)
                    || (self.bound.get(id))
                        .is_some_and(|b| b.member == "modules" && b.module == "sys")
            }
            Expr::Call(call) => {
                !self.binds_name("getattr")
                    && getattr_literal(call) == Some("modules")
                    && call.arguments.args.first().is_some_and(unknown)
            }
            Expr::Subscript(subscript) => {
                let literal = matches!(&*subscript.slice,
                    Expr::StringLiteral(key) if key.value.to_str() == "modules");
                let namespace = match &*subscript.value {
                    Expr::Call(call) => {
                        callee_text(call) == "vars"
                            && !self.binds_name("vars")
                            && call.arguments.args.first().is_some_and(unknown)
                    }
                    Expr::Attribute(attribute) => {
                        attribute.attr.as_str() == "__dict__" && unknown(&attribute.value)
                    }
                    _ => false,
                };
                literal && namespace
            }
            _ => false,
        }
    }

    /// Whether a value is one the walker knows to be a first-party module, class or def: a name
    /// (or the head of a chain) an import of a first-party module binds, a module-level class or
    /// def of the file.
    fn first_party_value(&self, value: &Expr) -> bool {
        let Some(dotted) = dotted_name(value) else {
            return false;
        };
        let head = dotted.split('.').next().unwrap_or_default();
        let imported = self.bound.get(head).is_some_and(|b| b.first_party);
        let defined = (self.defs.entries.iter()).any(|entry| {
            entry.parent == -1
                && match entry.node {
                    DefNode::Func(f) => f.name.as_str() == head,
                    DefNode::Class(c) => c.name.as_str() == head,
                }
        });
        imported || defined
    }

    /// Whether an expression may be the module `sys`: a name an import binds to it, a name the
    /// file assigns a name that may hold a module whose chain does not end at another one
    /// (`alias_target`), a name bound to a module value a literal names `sys` (`computed`), or
    /// `__import__("sys")` and `import_module("sys")`.
    fn is_sys(&self, expr: &'a Expr, scope: i64) -> bool {
        if self
            .protected(expr, scope)
            .is_some_and(|p| p.object == Object::Sys)
        {
            return true;
        }
        let sys = |id: &str| {
            (self.bound.get(id)).is_some_and(|b| b.module == "sys" && b.member.is_empty())
        };
        let tracked = |id: &str| {
            [scope, -1].iter().any(|scope| {
                self.computed.get(&(*scope, id)).is_some_and(|tracked| {
                    tracked.module.as_deref() == Some("sys") && tracked.member == Member::Module
                })
            })
        };
        match expr {
            Expr::Name(name) => {
                let id = name.id.as_str();
                sys(id)
                    || tracked(id)
                    || match self.alias_target(id, 0) {
                        Aliased::No => false,
                        Aliased::To(target) => sys(target),
                        Aliased::Unknown => true,
                    }
            }
            Expr::Call(call) => {
                let callee = callee_text(call);
                let last = callee.rsplit('.').next().unwrap_or_default();
                matches!(last, "__import__" | "import_module")
                    && matches!(call.arguments.args.first(),
                        Some(Expr::StringLiteral(m)) if m.value.to_str() == "sys")
            }
            _ => false,
        }
    }

    fn is_modules(&self, expr: &Expr) -> bool {
        match expr {
            Expr::Attribute(attribute) => attribute.attr.as_str() == "modules",
            Expr::Name(name) => {
                let id = name.id.as_str();
                self.modules_aliases.contains(id)
                    || self.bound.get(id).is_some_and(|b| b.member == "modules")
            }
            Expr::Call(call) => getattr_literal(call) == Some("modules"),
            _ => false,
        }
    }

    fn emit_string(&mut self, lit: &'a ast::ExprStringLiteral, at: At) {
        if !self.wants_any(&[Kind::Strs, Kind::Names, Kind::Tags]) {
            return;
        }
        let v = StrValue::of(lit, self.src);
        let value = v.text.as_str();
        let (l, c) = self.lines.pos(lit.range().start());
        if value.contains('<') && self.wants(Kind::Tags) {
            for name in tag_names(value) {
                self.out.tags.push(Tag {
                    site: at.site((l, c)),
                    name: name.to_string(),
                });
            }
        }
        if !value.contains('.') && !value.starts_with(|ch: char| ch.is_ascii_uppercase()) {
            return;
        }
        let parts = if v.parts.len() > 1 {
            Some(&v.parts)
        } else {
            None
        };
        let symbolic = is_symbolic(value, v.surrogate);
        let mut dotted = symbolic && is_dotted_path(value);
        if let Some(parts) = parts {
            dotted |= parts
                .iter()
                .any(|(p, s)| is_symbolic(p, *s) && is_dotted_path(p));
        }
        if !dotted {
            if symbolic && self.wants(Kind::Names) {
                let key = TextKey {
                    scope: at.scope,
                    header: at.header,
                    text: value.to_string(),
                };
                count(&mut self.out.names, key, l, c);
            }
            return;
        }
        if !self.wants(Kind::Strs) {
            return;
        }
        let (chain, up) = climb(&self.path);
        let parts = parts.map(|parts| {
            parts
                .iter()
                .map(|(p, s)| is_symbolic(p, *s).then(|| p.clone()))
                .collect()
        });
        self.out.strs.push(DottedStr {
            site: at.site((l, c)),
            value: symbolic.then(|| value.to_string()),
            chain,
            up,
            parts,
        });
    }

    /// What the module and each def bind of the names an import binds (`Scopes`).
    fn scope_names(&mut self, suite: &'a [Stmt]) {
        let module = ScopeNames::of(suite, None, self.bound);
        let defs: Vec<ScopeNames<'a>> = (self.defs.entries.iter())
            .map(|entry| match entry.node {
                DefNode::Func(f) => ScopeNames::of(&f.body, Some(&f.parameters), self.bound),
                DefNode::Class(c) => ScopeNames::of(&c.body, None, self.bound),
            })
            .collect();
        let escaping = (defs.iter())
            .flat_map(|names| {
                names
                    .imports
                    .iter()
                    .copied()
                    .filter(|id| names.declares(id))
            })
            .collect();
        self.scopes = Scopes {
            module,
            defs,
            escaping,
        };
    }

    /// Whether `id`, read or stored in `scope`, may be the name an import binds, by Python's
    /// scoping: the first function scope out from `scope` that binds `id` decides, skipping the
    /// class bodies on the way as Python does; else the module. A function that binds `id` by
    /// any other form (a parameter, an assignment, a `for`) holds a local. Where this reading may
    /// be wrong the answer is yes, so a read is kept, never dropped: a use in a class body (its
    /// lambdas and comprehensions too, which have scopes of their own this walk does not track),
    /// a name with `__` in it, an import under `global` or `nonlocal`
    /// (it binds outside its own scope), a module with a star import, and a scope this walk has
    /// no table for.
    fn import_visible(&self, id: &str, scope: i64) -> bool {
        let Scopes {
            module,
            defs,
            escaping,
        } = &self.scopes;
        // In a class, `__x` is compiled as `_Class__x`, in bindings, declarations and reads
        // alike, while these tables hold the written spelling. Both forms contain `__`, and a
        // name without it is never mangled, so its written spelling is exact.
        let mangled = id.contains("__");
        if mangled || escaping.contains(id) || self.defs.is_class(scope) {
            return true;
        }
        let mut at = scope;
        while at != -1 {
            let Some(names) = defs.get(at as usize) else {
                return true;
            };
            if !self.defs.is_class(at) {
                if names.global.contains(id) {
                    break;
                }
                if !names.nonlocal.contains(id) {
                    if names.imports.contains(id) {
                        return true;
                    }
                    if names.others.contains(id) {
                        return false;
                    }
                }
            }
            at = self.defs.entries[at as usize].parent;
        }
        module.star || module.imports.contains(id)
    }

    /// An import-bound name is a `refs` row when it is first-party and class-like, else a
    /// `uses` count. Another load may be a derived local: it becomes a candidate. `derived`
    /// needs the `refs` rows too: they seed the derivation.
    fn emit_ref(&mut self, name: &'a ast::ExprName, at: At) {
        self.emit_use(name, at);
        self.emit_module_value(name, at);
        if !self.wants_any(&[Kind::Refs, Kind::Derived, Kind::Uses, Kind::Listed]) {
            return;
        }
        let id = name.id.as_str();
        let (l, c) = self.lines.pos(name.range.start());
        // In a class, `__x` and `_Class__x` compile to one name, so an import written one way
        // binds a read written the other way. The rows keep the import's spelling, the one the
        // link step looks up, and a read both spellings may bind gets a row for each.
        let twin = match self.defs.class_around(at.scope) {
            Some(class) if id.contains("__") => mangle_twin(id, class),
            _ => None,
        };
        let spellings: Vec<&str> = std::iter::once(id)
            .chain(twin.as_deref())
            .filter(|spelling| {
                self.bound.contains_key(spelling) && self.import_visible(spelling, at.scope)
            })
            .collect();
        if spellings.is_empty() {
            if name.ctx == ExprContext::Load
                && self.wants(Kind::Derived)
                && self.stored.contains(id)
            {
                let (chain, up) = climb(&self.path);
                self.out.candidates.push(Ref {
                    site: at.site((l, c)),
                    root: id.to_string(),
                    chain,
                    up,
                    origin: None,
                });
            }
            return;
        }
        for spelling in spellings {
            self.emit_import_read(spelling, at, (l, c));
        }
    }

    /// One read of the name `id` an import binds, at `(l, c)`: a `refs` row or a `uses` count.
    fn emit_import_read(&mut self, id: &str, at: At, (l, c): (i64, i64)) {
        let binding = self.bound[id];
        let (chain, up) = climb(&self.path);
        if self.wants(Kind::Listed) {
            self.count_load(id, chain.is_empty() && listed(&up), l, c);
        }
        let attr_upper = chain
            .strip_prefix('.')
            .is_some_and(|rest| rest.starts_with(|ch: char| ch.is_ascii_uppercase()));
        if !(binding.first_party && (binding.class_like || attr_upper)) {
            if !self.wants(Kind::Uses) {
                return;
            }
            // `getattr(alias, NAME)` and `vars(alias)` read an attribute no one can name: `.?`.
            let attrs = if chain.is_empty() && computed_read(&self.path) {
                ".?"
            } else {
                leading_attrs(&chain)
            };
            let key = UseKey {
                scope: at.scope,
                header: at.header,
                root: id.to_string(),
                attrs: attrs.to_string(),
            };
            count(&mut self.out.uses, key, l, c);
            return;
        }
        if !self.wants_any(&[Kind::Refs, Kind::Derived]) {
            return;
        }
        self.out.refs.push(Ref {
            site: at.site((l, c)),
            root: id.to_string(),
            chain,
            up,
            origin: None,
        });
    }

    /// One load of an import-bound name, for the `listed` rows: a load that is the name itself and
    /// sits in a literal counts as listed.
    fn count_load(&mut self, name: &str, in_literal: bool, l: i64, c: i64) {
        let key = TextKey {
            scope: -1,
            header: -1,
            text: name.to_string(),
        };
        if in_literal {
            count(&mut self.out.listed, key.clone(), l, c);
        }
        count(&mut self.out.loads, key, l, c);
    }

    fn emit_watched(&mut self, dict: &'a ast::ExprDict, at: At) {
        if !self.wants(Kind::Watched) || self.config.watch_keys.is_empty() {
            return;
        }
        for item in &dict.items {
            let Some(Expr::StringLiteral(key)) = &item.key else {
                continue;
            };
            let key_text = key.value.to_str();
            if !self
                .config
                .watch_keys
                .iter()
                .any(|watched| watched == key_text)
            {
                continue;
            }
            let (chain, up) = climb(&self.path);
            let position = self.lines.pos(item.value.range().start());
            self.out.watched.push(WatchedKey {
                site: at.site(position),
                key: key_text.to_string(),
                value: self.enc.shallow(&item.value, self.src),
                chain,
                up,
            });
        }
    }
}

/// The argument a loader takes the module's name from: the first positional one, else `name=`.
fn module_argument(call: &ast::ExprCall) -> Option<&Expr> {
    if let Some(first) = call.arguments.args.first() {
        return Some(first);
    }
    let keyword = call
        .arguments
        .keywords
        .iter()
        .find(|k| k.arg.as_ref().is_some_and(|name| name.as_str() == "name"));
    keyword.map(|k| &k.value)
}

/// The two branches of a conditional (`a.b if test else c`), each a name or attribute chain or
/// null; None for anything else.
fn branch_chains(expr: &Expr) -> Option<[Option<String>; 2]> {
    let Expr::If(branches) = expr else {
        return None;
    };
    Some([chain_text(&branches.body), chain_text(&branches.orelse)])
}

/// The literal text a string built at run time starts with: the literal head of an f-string, the
/// left operand of `+`, the text before the first `{` of `"...".format(...)` or before the first
/// `%` of `"..." % x`. None when the expression builds no string from a literal head.
fn literal_head(expr: &Expr) -> Option<String> {
    let head = match expr {
        Expr::FString(fstring) => {
            let mut text = String::new();
            'parts: for part in &fstring.value {
                match part {
                    ast::FStringPartRef::Literal(literal) => text.push_str(&literal.value),
                    ast::FStringPartRef::FString(fs) => {
                        for element in &fs.elements {
                            let InterpolatedStringElement::Literal(literal) = element else {
                                break 'parts;
                            };
                            text.push_str(&literal.value);
                        }
                    }
                }
            }
            text
        }
        Expr::BinOp(binop) if binop.op == ast::Operator::Add => match binop.left.as_ref() {
            Expr::StringLiteral(literal) => literal.value.to_str().to_string(),
            left => literal_head(left)?,
        },
        Expr::BinOp(binop) if binop.op == ast::Operator::Mod => {
            let Expr::StringLiteral(literal) = binop.left.as_ref() else {
                return None;
            };
            let text = literal.value.to_str();
            text.split('%').next().unwrap_or("").to_string()
        }
        Expr::Call(call) => {
            let Expr::Attribute(attribute) = call.func.as_ref() else {
                return None;
            };
            let Expr::StringLiteral(literal) = attribute.value.as_ref() else {
                return None;
            };
            if attribute.attr.as_str() != "format" {
                return None;
            }
            let text = literal.value.to_str();
            text.split('{').next().unwrap_or("").to_string()
        }
        _ => return None,
    };
    (!head.is_empty()).then_some(head)
}

/// The text of a name or a chain of attributes on one (`a.b.c`); None for anything else.
fn dotted_name(expr: &Expr) -> Option<String> {
    match expr {
        Expr::Name(name) => Some(name.id.to_string()),
        Expr::Attribute(attribute) => Some(format!(
            "{}.{}",
            dotted_name(&attribute.value)?,
            attribute.attr
        )),
        _ => None,
    }
}

/// The attribute a parent frame reads of the value: `.name`, or `getattr(value, "name")`.
fn attribute_of(frame: Frame<'_>) -> Option<&str> {
    match frame {
        Frame::Attr(attribute) => Some(attribute),
        Frame::Arg(call, 0) => getattr_literal(call),
        _ => None,
    }
}

/// A value whose dunders are builtin on its own: a display, a list, set or dict comprehension,
/// a literal or an f-string.
/// The sub-expressions an expression may keep something of (`Walker::step`): a subscript's,
/// an attribute's or a starred value, a callee, an operand of a binary operation, a branch of a
/// conditional, an element of a list, tuple or set display.
fn contributors(expr: &Expr) -> Vec<&Expr> {
    match expr {
        Expr::Subscript(s) => vec![&*s.value],
        Expr::Attribute(a) => vec![&*a.value],
        Expr::Call(c) => vec![&*c.func],
        Expr::Starred(s) => vec![&*s.value],
        Expr::BinOp(b) => vec![&*b.left, &*b.right],
        Expr::If(i) => vec![&*i.body, &*i.orelse],
        Expr::List(l) => l.elts.iter().collect(),
        Expr::Tuple(t) => t.elts.iter().collect(),
        Expr::Set(s) => s.elts.iter().collect(),
        _ => Vec::new(),
    }
}

/// Whether a statement, or any statement in its blocks (not in a def or class it holds),
/// binds or unbinds `id`.
fn binds_anywhere(stmt: &Stmt, id: &str) -> bool {
    let mut names = Vec::new();
    statement_bindings(stmt, &mut names);
    names.contains(&id)
        || nested_bodies(stmt)
            .iter()
            .any(|body| body.iter().any(|s| binds_anywhere(s, id)))
}

/// Whether an expression loads the name `id` anywhere in it.
fn reads_name(expr: &Expr, id: &str) -> bool {
    struct Reads<'n> {
        id: &'n str,
        found: bool,
    }
    impl<'e> Visitor<'e> for Reads<'_> {
        fn visit_expr(&mut self, expr: &'e Expr) {
            if let Expr::Name(name) = expr
                && name.id.as_str() == self.id
            {
                self.found = true;
            }
            visitor::walk_expr(self, expr);
        }
    }
    let mut reads = Reads { id, found: false };
    reads.visit_expr(expr);
    reads.found
}

fn builtin_literal(expr: &Expr) -> bool {
    matches!(
        expr,
        Expr::List(_)
            | Expr::Tuple(_)
            | Expr::Set(_)
            | Expr::Dict(_)
            | Expr::ListComp(_)
            | Expr::SetComp(_)
            | Expr::DictComp(_)
            | Expr::StringLiteral(_)
            | Expr::BytesLiteral(_)
            | Expr::NumberLiteral(_)
            | Expr::BooleanLiteral(_)
            | Expr::NoneLiteral(_)
            | Expr::FString(_)
    )
}

/// A literal a comparison may meet with no first-party code: a string, bytes, a number, a
/// bool, `None` or `...`.
fn plain_literal(expr: &Expr) -> bool {
    matches!(
        expr,
        Expr::StringLiteral(_)
            | Expr::BytesLiteral(_)
            | Expr::NumberLiteral(_)
            | Expr::BooleanLiteral(_)
            | Expr::NoneLiteral(_)
            | Expr::EllipsisLiteral(_)
    )
}

/// An index or a slice of literals (family 7): an int (or a negated one), or a slice whose parts
/// are absent or such ints. Indexing by it runs no `__index__`.
fn index_literal(expr: &Expr) -> bool {
    let int = |expr: &Expr| match expr {
        Expr::NumberLiteral(number) => number.value.is_int(),
        Expr::UnaryOp(unary) => {
            matches!(unary.op, ast::UnaryOp::USub)
                && matches!(&*unary.operand, Expr::NumberLiteral(n) if n.value.is_int())
        }
        _ => false,
    };
    match expr {
        Expr::Slice(slice) => [&slice.lower, &slice.upper, &slice.step]
            .into_iter()
            .all(|part| part.as_deref().is_none_or(int)),
        _ => int(expr),
    }
}

/// Whether a call has a `*` or `**` argument: what it hands on no slot names.
fn has_star_arguments(call: &ast::ExprCall) -> bool {
    call.arguments.args.iter().any(Expr::is_starred_expr)
        || call.arguments.keywords.iter().any(|k| k.arg.is_none())
}

/// The text of an f-string with no fields (`f"name"`), which is a string constant; None when a
/// field is in it.
fn fstring_text(fstring: &ast::ExprFString) -> Option<String> {
    let mut text = String::new();
    for part in &fstring.value {
        match part {
            ast::FStringPartRef::Literal(literal) => text.push_str(&literal.value),
            ast::FStringPartRef::FString(fs) => {
                for element in &fs.elements {
                    let InterpolatedStringElement::Literal(literal) = element else {
                        return None;
                    };
                    text.push_str(&literal.value);
                }
            }
        }
    }
    Some(text)
}

/// The names a target binds: a name, or each name of an unpacking.
fn target_names<'a>(target: &'a Expr, out: &mut Vec<&'a str>) {
    match target {
        Expr::Name(name) => out.push(name.id.as_str()),
        Expr::Tuple(t) => t.elts.iter().for_each(|e| target_names(e, out)),
        Expr::List(l) => l.elts.iter().for_each(|e| target_names(e, out)),
        Expr::Starred(s) => target_names(&s.value, out),
        _ => {}
    }
}

/// The blocks a statement holds that run in its own scope (not a `def` or a `class` body).
fn nested_bodies(stmt: &Stmt) -> Vec<&[Stmt]> {
    match stmt {
        Stmt::If(i) => {
            let mut out = vec![i.body.as_slice()];
            out.extend(i.elif_else_clauses.iter().map(|c| c.body.as_slice()));
            out
        }
        Stmt::For(f) => vec![&f.body, &f.orelse],
        Stmt::While(w) => vec![&w.body, &w.orelse],
        Stmt::With(w) => vec![&w.body],
        Stmt::Try(t) => {
            let mut out = vec![t.body.as_slice()];
            out.extend(t.handlers.iter().map(|h| {
                let ast::ExceptHandler::ExceptHandler(h) = h;
                h.body.as_slice()
            }));
            out.push(&t.orelse);
            out.push(&t.finalbody);
            out
        }
        Stmt::Match(m) => m.cases.iter().map(|c| c.body.as_slice()).collect(),
        _ => Vec::new(),
    }
}

/// The names a body declares `global`, in its own statements and blocks (not nested scopes).
fn declared_global(body: &[Stmt]) -> HashSet<&str> {
    let mut out = HashSet::new();
    let mut stack = vec![body];
    while let Some(suite) = stack.pop() {
        for stmt in suite {
            if let Stmt::Global(g) = stmt {
                out.extend(g.names.iter().map(ruff_python_ast::Identifier::as_str));
            }
            stack.extend(nested_bodies(stmt));
        }
    }
    out
}

/// The names a body declares `nonlocal`, as `declared_global`.
fn declared_nonlocal(body: &[Stmt]) -> HashSet<&str> {
    let mut out = HashSet::new();
    let mut stack = vec![body];
    while let Some(suite) = stack.pop() {
        for stmt in suite {
            if let Stmt::Nonlocal(n) = stmt {
                out.extend(n.names.iter().map(ruff_python_ast::Identifier::as_str));
            }
            stack.extend(nested_bodies(stmt));
        }
    }
    out
}

/// What the module and each def (by def index) bind of the names an import binds, and the names
/// an import binds under `global` or `nonlocal`, outside its own scope (`escaping`).
#[derive(Default)]
struct Scopes<'a> {
    module: ScopeNames<'a>,
    defs: Vec<ScopeNames<'a>>,
    escaping: HashSet<&'a str>,
}

/// The other spelling of `id` that Python compiles to the same name inside the class `class`:
/// there a private name `__x` becomes `_Class__x`, with the class name's leading underscores
/// dropped. None when `id` is neither form, or the class name is only underscores.
fn mangle_twin(id: &str, class: &str) -> Option<String> {
    let prefix = class.trim_start_matches('_');
    if prefix.is_empty() {
        return None;
    }
    let private = |name: &str| name.starts_with("__") && !name.ends_with("__");
    if private(id) {
        return Some(format!("_{prefix}{id}"));
    }
    let rest = id.strip_prefix('_')?.strip_prefix(prefix)?;
    private(rest).then(|| rest.to_string())
}

/// What one scope (the module, a function or a class body) binds of the names an import binds
/// somewhere in the file, in its own statements and blocks (`statement_bindings`): by an import
/// (`imports`), by any other form or as a parameter (`others`); the names it declares `global`
/// or `nonlocal`; and whether it star-imports, which may bind any name (`star`).
#[derive(Default)]
struct ScopeNames<'a> {
    imports: HashSet<&'a str>,
    others: HashSet<&'a str>,
    global: HashSet<&'a str>,
    nonlocal: HashSet<&'a str>,
    star: bool,
}

impl<'a> ScopeNames<'a> {
    fn of(body: &'a [Stmt], parameters: Option<&'a ast::Parameters>, bound: &Bound<'a>) -> Self {
        let mut out = ScopeNames {
            global: declared_global(body),
            nonlocal: declared_nonlocal(body),
            ..ScopeNames::default()
        };
        let parameters = parameters.into_iter().flat_map(|p| p.iter());
        out.others.extend(parameters.map(|p| p.name().as_str()));
        let mut stack = vec![body];
        while let Some(suite) = stack.pop() {
            for stmt in suite {
                let mut names = Vec::new();
                statement_bindings(stmt, &mut names);
                let names = names.into_iter().filter(|name| bound.contains_key(name));
                if let Stmt::ImportFrom(i) = stmt {
                    out.star |= i.names.iter().any(|alias| alias.name.as_str() == "*");
                }
                if matches!(stmt, Stmt::Import(_) | Stmt::ImportFrom(_)) {
                    out.imports.extend(names);
                } else {
                    out.others.extend(names);
                }
                stack.extend(nested_bodies(stmt));
            }
        }
        out
    }

    fn declares(&self, id: &str) -> bool {
        self.global.contains(id) || self.nonlocal.contains(id)
    }
}

/// Every binding of a name in the module's scope, by name: how many, and the first binding
/// statement's position (`binds` rows). It counts each binding form of the module's own
/// statements and blocks (`statement_bindings`), and each binding that a function or class body
/// anywhere makes of a name it declares `global`. A star import names no binding, so it is not
/// counted.
pub(crate) fn module_bindings(body: &[Stmt], lines: &LineIndex) -> Counts<TextKey> {
    let mut out = Counts::new();
    count_bindings(body, None, lines, &mut out);
    out
}

/// `module_bindings` in one scope's body: every name it binds for the module itself (`global`
/// None), else the names it binds that `global` holds. A function or class body inside it is a
/// scope of its own, read for the names it declares `global`.
fn count_bindings(
    body: &[Stmt],
    global: Option<&HashSet<&str>>,
    lines: &LineIndex,
    out: &mut Counts<TextKey>,
) {
    // A function or class body with no `global` binds nothing of the module's.
    let counts_any = global.is_none_or(|global| !global.is_empty());
    let mut stack = vec![body];
    while let Some(suite) = stack.pop() {
        for stmt in suite {
            if counts_any {
                let mut names = Vec::new();
                statement_bindings(stmt, &mut names);
                names.retain(|name| global.is_none_or(|global| global.contains(name)));
                let (l, c) = lines.pos(stmt.range().start());
                for name in names {
                    let key = TextKey {
                        scope: -1,
                        header: -1,
                        text: name.to_string(),
                    };
                    count(out, key, l, c);
                }
            }
            let scope_body = match stmt {
                Stmt::FunctionDef(f) => Some(&f.body),
                Stmt::ClassDef(c) => Some(&c.body),
                _ => None,
            };
            if let Some(inner) = scope_body {
                count_bindings(inner, Some(&declared_global(inner)), lines, out);
            }
            stack.extend(nested_bodies(stmt));
        }
    }
}

/// Every name one statement binds in its own scope, by every form the language has, not
/// counting the statements of its blocks or the bodies of a function or a class: the names its
/// targets store or delete (an assignment, an annotated name, `for`, `with`, `del`), a walrus in
/// anything the scope evaluates (decorators, parameter defaults and annotations, a return
/// annotation, bases and class keywords, a lambda's defaults, a comprehension's first iterable
/// and, for a walrus, the rest of it), `except ... as`, capture patterns (`as`, `*rest`,
/// `**rest`), imports, `def`, `class` and `type`. A simple annotated name binds even with no
/// value, as `CPython`'s symbol table counts it. `global` and `nonlocal` bind nothing: they say
/// which scope the other forms bind in (`declared_global`).
#[expect(clippy::too_many_lines, reason = "one arm per kind of syntax node")]
fn statement_bindings<'a>(stmt: &'a Stmt, out: &mut Vec<&'a str>) {
    let mut names = BoundNames {
        out: Vec::new(),
        inner: false,
    };
    match stmt {
        Stmt::FunctionDef(f) => {
            names.out.push(f.name.as_str());
            for decorator in &f.decorator_list {
                names.visit_expr(&decorator.expression);
            }
            names.parameters(&f.parameters);
            if let Some(returns) = &f.returns {
                names.visit_expr(returns);
            }
        }
        Stmt::ClassDef(c) => {
            names.out.push(c.name.as_str());
            for decorator in &c.decorator_list {
                names.visit_expr(&decorator.expression);
            }
            if let Some(arguments) = &c.arguments {
                arguments.args.iter().for_each(|a| names.visit_expr(a));
                arguments
                    .keywords
                    .iter()
                    .for_each(|k| names.visit_expr(&k.value));
            }
        }
        Stmt::Assign(a) => {
            a.targets.iter().for_each(|t| names.visit_expr(t));
            names.visit_expr(&a.value);
        }
        Stmt::AnnAssign(a) => {
            if a.simple || a.value.is_some() {
                names.visit_expr(&a.target);
            }
            names.visit_expr(&a.annotation);
            if let Some(value) = &a.value {
                names.visit_expr(value);
            }
        }
        Stmt::AugAssign(a) => {
            names.visit_expr(&a.target);
            names.visit_expr(&a.value);
        }
        Stmt::For(f) => {
            names.visit_expr(&f.target);
            names.visit_expr(&f.iter);
        }
        Stmt::With(w) => {
            for item in &w.items {
                names.visit_expr(&item.context_expr);
                if let Some(vars) = &item.optional_vars {
                    names.visit_expr(vars);
                }
            }
        }
        Stmt::Delete(d) => d.targets.iter().for_each(|t| names.visit_expr(t)),
        Stmt::Try(t) => {
            for handler in &t.handlers {
                let ast::ExceptHandler::ExceptHandler(h) = handler;
                if let Some(kind) = &h.type_ {
                    names.visit_expr(kind);
                }
                if let Some(name) = &h.name {
                    names.out.push(name.as_str());
                }
            }
        }
        Stmt::Match(m) => {
            names.visit_expr(&m.subject);
            for case in &m.cases {
                names.visit_pattern(&case.pattern);
                if let Some(guard) = &case.guard {
                    names.visit_expr(guard);
                }
            }
        }
        Stmt::Import(i) => {
            for alias in &i.names {
                let name = alias.name.as_str();
                let bound = alias
                    .asname
                    .as_ref()
                    .map(ruff_python_ast::Identifier::as_str);
                names
                    .out
                    .push(bound.unwrap_or(name.split('.').next().unwrap_or(name)));
            }
        }
        Stmt::ImportFrom(i) => {
            for alias in &i.names {
                if alias.name.as_str() != "*" {
                    let bound = alias.asname.as_ref().unwrap_or(&alias.name);
                    names.out.push(bound.as_str());
                }
            }
        }
        Stmt::TypeAlias(t) => names.visit_expr(&t.name),
        Stmt::Expr(e) => names.visit_expr(&e.value),
        Stmt::Return(r) => r.value.iter().for_each(|v| names.visit_expr(v)),
        Stmt::If(i) => {
            names.visit_expr(&i.test);
            for clause in &i.elif_else_clauses {
                clause.test.iter().for_each(|t| names.visit_expr(t));
            }
        }
        Stmt::While(w) => names.visit_expr(&w.test),
        Stmt::Assert(a) => {
            names.visit_expr(&a.test);
            a.msg.iter().for_each(|m| names.visit_expr(m));
        }
        Stmt::Raise(r) => {
            r.exc.iter().for_each(|e| names.visit_expr(e));
            r.cause.iter().for_each(|c| names.visit_expr(c));
        }
        _ => {}
    }
    out.extend(names.out);
}

/// The names an expression binds in the scope that evaluates it (`statement_bindings`): stored
/// or deleted names and walrus targets, a lambda's defaults (not its body), a comprehension's
/// first iterable; inside a comprehension's own scope (`inner`) only a walrus binds, in the
/// enclosing scope.
struct BoundNames<'a> {
    out: Vec<&'a str>,
    inner: bool,
}

impl<'a> Visitor<'a> for BoundNames<'a> {
    fn visit_expr(&mut self, expr: &'a Expr) {
        match expr {
            Expr::Name(name) if matches!(name.ctx, ExprContext::Store | ExprContext::Del) => {
                if !self.inner {
                    self.out.push(name.id.as_str());
                }
                return;
            }
            Expr::Named(named) => {
                if let Expr::Name(target) = &*named.target {
                    self.out.push(target.id.as_str());
                }
                self.visit_expr(&named.value);
                return;
            }
            Expr::Lambda(lambda) => {
                if let Some(parameters) = &lambda.parameters {
                    self.parameters(parameters);
                }
                return;
            }
            Expr::ListComp(ast::ExprListComp {
                elt, generators, ..
            })
            | Expr::SetComp(ast::ExprSetComp {
                elt, generators, ..
            })
            | Expr::Generator(ast::ExprGenerator {
                elt, generators, ..
            }) => {
                self.comprehension(&[elt], generators);
                return;
            }
            Expr::DictComp(c) => {
                match &c.key {
                    Some(key) => self.comprehension(&[key, &c.value], &c.generators),
                    None => self.comprehension(&[&c.value], &c.generators),
                }
                return;
            }
            _ => {}
        }
        visitor::walk_expr(self, expr);
    }

    fn visit_pattern(&mut self, pattern: &'a Pattern) {
        match pattern {
            Pattern::MatchAs(p) => p.name.iter().for_each(|n| self.out.push(n.as_str())),
            Pattern::MatchStar(p) => p.name.iter().for_each(|n| self.out.push(n.as_str())),
            Pattern::MatchMapping(p) => p.rest.iter().for_each(|n| self.out.push(n.as_str())),
            _ => {}
        }
        visitor::walk_pattern(self, pattern);
    }
}

impl<'a> BoundNames<'a> {
    /// The defaults and annotations of a parameter list, which the enclosing scope evaluates.
    fn parameters(&mut self, parameters: &'a ast::Parameters) {
        for parameter in parameters {
            if let Some(default) = parameter.default() {
                self.visit_expr(default);
            }
            if let Some(annotation) = parameter.annotation() {
                self.visit_expr(annotation);
            }
        }
    }

    /// A comprehension: its first iterable runs in the enclosing scope; its element, its other
    /// iterables and its conditions in its own, where only a walrus binds the enclosing scope.
    /// Its targets are its own.
    fn comprehension(&mut self, parts: &[&'a Expr], generators: &'a [ast::Comprehension]) {
        if let Some(first) = generators.first() {
            self.visit_expr(&first.iter);
        }
        let outer = self.inner;
        self.inner = true;
        for part in parts {
            self.visit_expr(part);
        }
        for (index, generator) in generators.iter().enumerate() {
            if index > 0 {
                self.visit_expr(&generator.iter);
            }
            generator.ifs.iter().for_each(|i| self.visit_expr(i));
        }
        self.inner = outer;
    }
}

/// Every binding a file makes in any scope by a form other than an import, by name and how
/// many (the callee check: `Walker::binds_name`): a name stored or deleted (a comprehension's
/// target too), a capture pattern, `except ... as`, `def`, `class`, `global` and `nonlocal`;
/// besides, the names of every parameter, and whether the file star-imports anything.
#[derive(Default)]
struct OtherBindings<'a> {
    counts: HashMap<&'a str, usize>,
    parameters: HashSet<&'a str>,
    star: bool,
}

impl<'a> OtherBindings<'a> {
    fn bind(&mut self, name: &'a str) {
        *self.counts.entry(name).or_insert(0) += 1;
    }
}

impl<'a> Visitor<'a> for OtherBindings<'a> {
    fn visit_stmt(&mut self, stmt: &'a Stmt) {
        match stmt {
            Stmt::FunctionDef(f) => self.bind(f.name.as_str()),
            Stmt::ClassDef(c) => self.bind(c.name.as_str()),
            Stmt::Global(g) => g.names.iter().for_each(|n| self.bind(n.as_str())),
            Stmt::Nonlocal(n) => n.names.iter().for_each(|n| self.bind(n.as_str())),
            Stmt::ImportFrom(i) if i.names.iter().any(|a| a.name.as_str() == "*") => {
                self.star = true;
            }
            _ => {}
        }
        visitor::walk_stmt(self, stmt);
    }

    fn visit_expr(&mut self, expr: &'a Expr) {
        if let Expr::Name(name) = expr
            && matches!(name.ctx, ExprContext::Store | ExprContext::Del)
        {
            self.bind(name.id.as_str());
        }
        visitor::walk_expr(self, expr);
    }

    fn visit_parameter(&mut self, parameter: &'a ast::Parameter) {
        self.parameters.insert(parameter.name.as_str());
        visitor::walk_parameter(self, parameter);
    }

    fn visit_except_handler(&mut self, handler: &'a ast::ExceptHandler) {
        let ast::ExceptHandler::ExceptHandler(h) = handler;
        if let Some(name) = &h.name {
            self.bind(name.as_str());
        }
        visitor::walk_except_handler(self, handler);
    }

    fn visit_pattern(&mut self, pattern: &'a Pattern) {
        match pattern {
            Pattern::MatchAs(p) => p.name.iter().for_each(|n| self.bind(n.as_str())),
            Pattern::MatchStar(p) => p.name.iter().for_each(|n| self.bind(n.as_str())),
            Pattern::MatchMapping(p) => p.rest.iter().for_each(|n| self.bind(n.as_str())),
            _ => {}
        }
        visitor::walk_pattern(self, pattern);
    }
}

/// The names a file binds, in any scope, to a module object the patch check cannot name: a
/// call of an import entry point or of `vars` or `globals` (`__import__("builtins")`,
/// `importlib.import_module("builtins")`), anything reached through `__self__`, `__globals__`,
/// `__dict__`, `__builtins__` or `modules`, or another such name.
fn module_objects(suite: &[Stmt]) -> HashSet<&str> {
    let mut bindings = ValueBindings::default();
    bindings.visit_body(suite);
    let mut out: HashSet<&str> = HashSet::new();
    loop {
        let before = out.len();
        for (name, value) in &bindings.pairs {
            if !out.contains(name) && module_object(value, &out) {
                out.insert(name);
            }
        }
        if out.len() == before {
            return out;
        }
    }
}

/// Whether a value is a module object the patch check cannot name (`module_objects`).
fn module_object(value: &Expr, known: &HashSet<&str>) -> bool {
    match value {
        Expr::Call(call) => {
            let callee = callee_text(call);
            let last = callee.rsplit('.').next().unwrap_or_default();
            ENTRY_POINTS.contains(&last) || matches!(last, "vars" | "globals")
        }
        Expr::Attribute(attribute) => {
            matches!(
                attribute.attr.as_str(),
                "__self__" | "__globals__" | "__dict__" | "__builtins__" | "modules"
            ) || module_object(&attribute.value, known)
        }
        Expr::Subscript(subscript) => module_object(&subscript.value, known),
        Expr::Name(name) => known.contains(name.id.as_str()) || name.id.as_str() == "__builtins__",
        _ => false,
    }
}

/// Where a `pkgutil.iter_modules` item's uses are read (`Walker::items_named`): a
/// comprehension, or the whole scope of a `for` statement.
enum ItemRegion<'a> {
    Expr(&'a Expr),
    Scope(i64),
}

/// The uses of an item name other than `.name` and `.ispkg` (or, `unpacked`, any read of the
/// finder unpacked into it).
struct ItemUses<'n> {
    name: &'n str,
    unpacked: bool,
    other: bool,
}

impl<'a> Visitor<'a> for ItemUses<'_> {
    fn visit_expr(&mut self, expr: &'a Expr) {
        match expr {
            Expr::Attribute(attribute)
                if !self.unpacked
                    && attribute.ctx.is_load()
                    && matches!(attribute.attr.as_str(), "name" | "ispkg")
                    && matches!(&*attribute.value, Expr::Name(n) if n.id.as_str() == self.name) => {
            }
            Expr::Name(name) if name.id.as_str() == self.name && name.ctx == ExprContext::Load => {
                self.other = true;
            }
            _ => visitor::walk_expr(self, expr),
        }
    }
}

/// `getattr(x, NAME)` (two or three arguments, no keyword) whose NAME is no string literal.
fn computed_getattr_call(call: &ast::ExprCall) -> bool {
    let args = &call.arguments.args;
    matches!(call.func.as_ref(), Expr::Name(callee) if callee.id.as_str() == "getattr")
        && call.arguments.keywords.is_empty()
        && (2..=3).contains(&args.len())
        && !args[1].is_string_literal_expr()
        && !args.iter().any(Expr::is_starred_expr)
}

/// The names `importlib.util.module_from_spec(spec)` is bound to in a body (`Walker::spec_untouched`):
/// a plain assignment to one name.
fn spec_modules<'a>(body: &'a [Stmt], spec: &str) -> Vec<&'a str> {
    let mut out = Vec::new();
    let mut stack = vec![body];
    while let Some(suite) = stack.pop() {
        for stmt in suite {
            if let Stmt::Assign(assign) = stmt
                && let [Expr::Name(target)] = assign.targets.as_slice()
                && module_from_spec(&assign.value, spec)
            {
                out.push(target.id.as_str());
            }
            stack.extend(nested_bodies(stmt));
        }
    }
    out
}

/// `importlib.util.module_from_spec(spec)` (any receiver), with `spec` its one argument.
fn module_from_spec(value: &Expr, spec: &str) -> bool {
    let Expr::Call(call) = value else {
        return false;
    };
    callee_text(call).rsplit('.').next() == Some("module_from_spec")
        && call.arguments.keywords.is_empty()
        && matches!(call.arguments.args.as_ref(), [Expr::Name(n)] if n.id.as_str() == spec)
}

/// The uses of a spec name that may change it before its `sys.modules` store
/// (`Walker::spec_untouched`).
struct SpecUses<'n> {
    spec: &'n str,
    /// A spec with the standard source loader: `.loader`, `is None` and `module_from_spec`.
    source: bool,
    before: TextSize,
    /// The names `module_from_spec(spec)` is bound to: no use before the store.
    modules: Vec<&'n str>,
    /// Where the outermost def, lambda or class around the node starts: a use there counts when
    /// that statement comes before the store (it may run before it); one after cannot.
    nested: Option<TextSize>,
    other: bool,
}

impl SpecUses<'_> {
    fn counts(&self, at: TextSize) -> bool {
        self.nested.unwrap_or(at) < self.before
    }

    fn enter(&mut self, at: TextSize) -> Option<TextSize> {
        let outer = self.nested;
        self.nested = Some(outer.unwrap_or(at));
        outer
    }

    fn is_spec(&self, expr: &Expr) -> bool {
        matches!(expr, Expr::Name(n) if n.id.as_str() == self.spec)
    }
}

impl<'a> Visitor<'a> for SpecUses<'_> {
    fn visit_stmt(&mut self, stmt: &'a Stmt) {
        match stmt {
            Stmt::FunctionDef(_) | Stmt::ClassDef(_) => {
                let outer = self.enter(stmt.range().start());
                visitor::walk_stmt(self, stmt);
                self.nested = outer;
            }
            // `module = importlib.util.module_from_spec(spec)`: the module's binding.
            Stmt::Assign(assign)
                if self.source
                    && matches!(assign.targets.as_slice(), [Expr::Name(_)])
                    && module_from_spec(&assign.value, self.spec) => {}
            _ => visitor::walk_stmt(self, stmt),
        }
    }

    fn visit_expr(&mut self, expr: &'a Expr) {
        match expr {
            Expr::Lambda(_) => {
                let outer = self.enter(expr.range().start());
                visitor::walk_expr(self, expr);
                self.nested = outer;
            }
            Expr::Attribute(attribute)
                if self.is_spec(&attribute.value)
                    && attribute.ctx.is_load()
                    && (attribute.attr.as_str() == "name"
                        || (self.source && attribute.attr.as_str() == "loader")) => {}
            Expr::Compare(compare)
                if self.source
                    && compare.operands.len() == 2
                    && self.is_spec(&compare.operands[0])
                    && compare
                        .ops
                        .iter()
                        .all(|op| matches!(op, ast::CmpOp::Is | ast::CmpOp::IsNot))
                    && compare.operands[1].is_none_literal_expr() => {}
            Expr::Name(name) if name.ctx != ExprContext::Store => {
                let id = name.id.as_str();
                let named = id == self.spec || self.modules.contains(&id);
                if named && self.counts(name.range.start()) {
                    self.other = true;
                }
            }
            _ => visitor::walk_expr(self, expr),
        }
    }
}

/// The code of a file that may bind a module-level name with no assignment statement (family 2).
#[derive(Default)]
struct NamespaceWriters {
    /// The namespace itself: `globals`, `exec` or `eval` named anywhere, `vars()` or `locals()`
    /// with no argument, or a frame's namespace (`f_globals`, `f_locals`) or a function's
    /// (`__globals__`).
    namespace: bool,
    /// The own module by `__name__` (`sys.modules[__name__]`, `import_module(__name__)`).
    own_module: bool,
    /// A way to set an attribute that a store of another name does not show: `.__name__` stored,
    /// `setattr`, `delattr`, `vars` or `__dict__`.
    setter: bool,
}

impl NamespaceWriters {
    fn of(suite: &[Stmt]) -> Self {
        let mut writers = Self::default();
        writers.visit_body(suite);
        writers
    }

    fn found(&self) -> bool {
        self.namespace || self.own_module
    }

    /// Whether the file may set its own `__name__`. A script often names its own module only to
    /// hand it on (`plugins=[sys.modules[__name__]]`), so that alone is not enough.
    fn sets_main_name(&self) -> bool {
        self.namespace || (self.own_module && self.setter)
    }
}

impl<'a> Visitor<'a> for NamespaceWriters {
    fn visit_expr(&mut self, expr: &'a Expr) {
        let own = |key: &Expr| matches!(key, Expr::Name(n) if n.id.as_str() == "__name__");
        match expr {
            Expr::Name(name) => match name.id.as_str() {
                "globals" | "exec" | "eval" => self.namespace = true,
                "setattr" | "delattr" | "vars" => self.setter = true,
                _ => {}
            },
            Expr::Call(call) => {
                let callee = callee_text(call);
                let last = callee.rsplit('.').next().unwrap_or_default();
                let bare = call.arguments.args.is_empty() && call.arguments.keywords.is_empty();
                self.namespace |= matches!(last, "vars" | "locals") && bare;
                self.own_module |= matches!(last, "import_module" | "__import__")
                    && call.arguments.args.first().is_some_and(own);
            }
            Expr::Subscript(subscript) => self.own_module |= own(&subscript.slice),
            Expr::Attribute(attribute) => match attribute.attr.as_str() {
                "f_globals" | "f_locals" | "__globals__" => self.namespace = true,
                "__dict__" | "__setattr__" | "__delattr__" => self.setter = true,
                "__name__" => self.setter |= attribute.ctx != ExprContext::Load,
                _ => {}
            },
            _ => {}
        }
        visitor::walk_expr(self, expr);
    }
}

/// Each name a file binds to a value, in any scope: a name target of `=`, of `:` with a value,
/// and of a walrus (`pairs`); and each name a `for` or a comprehension binds to the items of an
/// iterable (`items`).
#[derive(Default)]
struct ValueBindings<'a> {
    pairs: Vec<(&'a str, &'a Expr)>,
    items: Vec<(&'a str, &'a Expr)>,
}

impl<'a> ValueBindings<'a> {
    fn items_of(&mut self, target: &'a Expr, iterable: &'a Expr) {
        let mut names = Vec::new();
        target_names(target, &mut names);
        self.items
            .extend(names.into_iter().map(|name| (name, iterable)));
    }
}

impl<'a> Visitor<'a> for ValueBindings<'a> {
    fn visit_stmt(&mut self, stmt: &'a Stmt) {
        match stmt {
            Stmt::Assign(a) => {
                for target in &a.targets {
                    if let Expr::Name(name) = target {
                        self.pairs.push((name.id.as_str(), &a.value));
                    }
                }
            }
            Stmt::AnnAssign(a) => {
                if let (Expr::Name(name), Some(value)) = (&*a.target, &a.value) {
                    self.pairs.push((name.id.as_str(), value));
                }
            }
            Stmt::For(f) => self.items_of(&f.target, &f.iter),
            _ => {}
        }
        visitor::walk_stmt(self, stmt);
    }

    fn visit_expr(&mut self, expr: &'a Expr) {
        if let Expr::Named(named) = expr
            && let Expr::Name(name) = &*named.target
        {
            self.pairs.push((name.id.as_str(), &named.value));
        }
        visitor::walk_expr(self, expr);
    }

    fn visit_comprehension(&mut self, comprehension: &'a ast::Comprehension) {
        self.items_of(&comprehension.target, &comprehension.iter);
        visitor::walk_comprehension(self, comprehension);
    }
}

/// T2: the value bound to names (comma-separated) is an alias of it; any other target escapes.
fn alias<'a>(targets: &[Expr]) -> Outcome<'a> {
    let names: Option<Vec<&str>> = (targets.iter())
        .map(|target| match target {
            Expr::Name(name) => Some(name.id.as_str()),
            _ => None,
        })
        .collect();
    match names {
        Some(names) => Outcome::Alias(names.join(",")),
        None => Outcome::Escape,
    }
}

/// Read when an entry accepts the site, else it escapes.
fn read_if<'a>(read: bool) -> Outcome<'a> {
    if read { Outcome::Read } else { Outcome::Escape }
}

/// `"...".format(...)` on a string literal (T12).
fn is_format_call(call: &ast::ExprCall) -> bool {
    matches!(call.func.as_ref(), Expr::Attribute(method)
        if method.attr.as_str() == "format" && method.value.is_string_literal_expr())
}

/// Whether a name is a dunder (`__x__`).
fn is_dunder(name: &str) -> bool {
    name.len() > 4 && name.starts_with("__") && name.ends_with("__")
}

/// The protected object a full name an import binds is (round 11): `sys` itself or an import hook
/// of it (shared machinery), `builtins` itself, or a module or member of `importlib` (but
/// `importlib.metadata` and `importlib.resources`), `pkgutil`, `zipimport`, `site` or the frozen
/// bootstrap modules. `sys.modules` and every other member of `sys` or `builtins` are none.
fn object_of_origin(origin: &str) -> Option<Object> {
    let mut parts = origin.split('.');
    let head = parts.next()?;
    let second = parts.next();
    match head {
        "sys" => match second {
            None => Some(Object::Sys),
            Some(hook) if HOOKS.contains(&hook) => Some(Object::Machinery),
            Some(_) => None,
        },
        "builtins" => second.is_none().then_some(Object::Builtins),
        "importlib" => match second {
            Some("metadata" | "resources") => None,
            _ => Some(Object::Machinery),
        },
        "pkgutil"
        | "zipimport"
        | "site"
        | "_frozen_importlib"
        | "_frozen_importlib_external"
        | "_imp" => Some(Object::Machinery),
        _ => None,
    }
}

/// The name an `iter_modules` loop binds to each item's finder (`Walker::iter_modules_read`): a
/// plain name target, or the first of three plain names.
fn loop_target(target: &Expr) -> Option<&str> {
    match target {
        Expr::Name(name) => Some(name.id.as_str()),
        Expr::Tuple(tuple) if tuple.elts.len() == 3 => {
            tuple.elts[0].as_name_expr().map(|n| n.id.as_str())
        }
        _ => None,
    }
}
