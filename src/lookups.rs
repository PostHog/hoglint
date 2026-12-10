//! The module a loader call in a module `__getattr__` loads, when its first argument is built
//! only from a lookup in a module-level dict (a PEP 562 lazy map):
//!
//! ```python
//! _B = "products.x.backend."
//! _LAZY = {"Thing": "logic.things"}
//!
//! def __getattr__(name):
//!     module = _LAZY.get(name)
//!     if module is None:
//!         raise AttributeError(name)
//!     return getattr(importlib.import_module(_B + module), name)
//! ```
//!
//! The walk keeps the argument's shape (`Lookup`): each choice of pieces it can be, a choice
//! guarded by `value.startswith("...")` when a conditional picks it. The link reads the dict's
//! values and the constants and gives one edge per module. A lookup that finds no value gives
//! `None`, and no module loads by it, so whatever key the lookup takes, every module the call
//! can load is one the choices build from a value of the dict.
//!
//! The shape stays unread, and the call keeps its unknown, unless each of these holds:
//! - the value is one lookup, `M.get(key)` (one argument) or `M[key]`, written in the argument
//!   or in a local the function binds once to it; a second lookup, even in the same dict, is a
//!   value of its own, and the walk does not pair the values of two lookups;
//! - each other local the argument goes through is bound once, to a value read this way;
//! - every other name it reads is a module-level name the function does not bind (the link
//!   reads it as a constant string, or leaves the call unread);
//! - `M` is bound once in the file, by a module-level assignment of a dict display, and every
//!   other use of it in the file only reads it (`M.get`, `M[key]`, `key in M`, `*M`, a loop over
//!   it, or a builtin the file does not bind, such as `sorted(M)`);
//! - the walk reads at most `MAX_STEPS` expressions and keeps at most `MAX_PIECES` pieces, so a
//!   local repeated in many fields of many locals cannot blow up.

use crate::defs::DefTable;
use crate::loops::binding_counts;
use crate::value::{Choice, Lookup, Piece};
use ruff_python_ast::visitor::{self, Visitor};
use ruff_python_ast::{self as ast, Expr, ExprContext, InterpolatedStringElement, Stmt};
use ruff_text_size::{Ranged, TextSize};
use std::collections::{HashMap, HashSet};

/// How many locals deep the argument may go (`target = a if t else b`, then `a = _B + m`).
const MAX_DEPTH: usize = 4;
/// How many choices the argument may build before it stays unread.
const MAX_CHOICES: usize = 16;
/// How many pieces all the choices may hold together before the argument stays unread.
const MAX_PIECES: usize = 256;
/// How many expressions the walk may read for one argument before it stays unread.
const MAX_STEPS: usize = 256;
/// The methods of a dict that read it.
const READ_METHODS: [&str; 4] = ["get", "keys", "values", "items"];
/// The builtins that only read the dict they take.
const READ_BUILTINS: [&str; 7] = ["sorted", "list", "tuple", "set", "frozenset", "len", "iter"];

/// The shape of a loader's first argument in `function`, a module-level `__getattr__`, when the
/// argument is built only from a lookup in a module-level dict of `suite`; None for anything
/// else.
pub(crate) fn lookup_read<'a>(
    function: &'a ast::StmtFunctionDef,
    argument: &'a Expr,
    suite: &'a [Stmt],
    defs: &DefTable<'a>,
) -> Option<Lookup> {
    let (local, star) = binding_counts(&function.body, defs);
    if star {
        return None;
    }
    let mut reader = Reader {
        function,
        local,
        map: None,
        lookup: None,
        steps: 0,
    };
    let choices = reader.choices(argument, 0)?;
    let map = reader.map?;
    let reads_value = |choice: &Choice| choice.1.iter().any(Option::is_none);
    if !choices.iter().all(reads_value) || !map_kept(map, suite, defs) {
        return None;
    }
    Some(Lookup {
        m: map.to_string(),
        a: choices,
    })
}

struct Reader<'a> {
    function: &'a ast::StmtFunctionDef,
    /// How many times the function's body binds each name.
    local: HashMap<&'a str, u32>,
    /// The dict the value is looked up in; one dict per argument.
    map: Option<&'a str>,
    /// Where the one lookup the value comes from starts; one lookup per argument.
    lookup: Option<TextSize>,
    /// How many expressions the walk has read (`MAX_STEPS`).
    steps: usize,
}

impl<'a> Reader<'a> {
    /// The choices an expression can be; None when it is anything this does not read.
    fn choices(&mut self, expr: &'a Expr, depth: usize) -> Option<Vec<Choice>> {
        self.steps += 1;
        if depth > MAX_DEPTH || self.steps > MAX_STEPS {
            return None;
        }
        match expr {
            Expr::StringLiteral(literal) => Some(vec![text(literal.value.to_str())]),
            Expr::Subscript(_) | Expr::Call(_) if self.is_lookup(expr) => {
                Some(vec![Choice(None, vec![None])])
            }
            Expr::Name(name) => self.name_choices(name.id.as_str(), depth),
            Expr::BinOp(binop) if binop.op == ast::Operator::Add => {
                let left = self.choices(&binop.left, depth)?;
                let right = self.choices(&binop.right, depth)?;
                concat(&left, &right)
            }
            Expr::FString(fstring) => self.fstring_choices(fstring, depth),
            Expr::If(conditional) => {
                let (prefix, holds) = self.startswith_test(&conditional.test)?;
                let mut out = Vec::new();
                for (branch, when) in [(&conditional.body, holds), (&conditional.orelse, !holds)] {
                    for choice in self.choices(branch, depth)? {
                        if choice.0.is_some() {
                            return None;
                        }
                        out.push(Choice(Some((prefix.clone(), when)), choice.1));
                    }
                }
                Some(out)
            }
            _ => None,
        }
    }

    /// A name: the looked-up value, a local bound once to a value this reads, or a module-level
    /// name the function does not bind (a constant the link reads).
    fn name_choices(&mut self, name: &'a str, depth: usize) -> Option<Vec<Choice>> {
        if self.is_parameter(name) {
            return None;
        }
        if self.is_value(name) {
            return Some(vec![Choice(None, vec![None])]);
        }
        match self.local.get(name).copied().unwrap_or(0) {
            0 => Some(vec![Choice(
                None,
                vec![Some(Piece::Chain(name.to_string()))],
            )]),
            1 => {
                let value = assigned_once(&self.function.body, name)?;
                self.choices(value, depth + 1)
            }
            _ => None,
        }
    }

    fn fstring_choices(
        &mut self,
        fstring: &'a ast::ExprFString,
        depth: usize,
    ) -> Option<Vec<Choice>> {
        let mut out = vec![Choice(None, Vec::new())];
        for part in &fstring.value {
            let elements = match part {
                ast::FStringPartRef::Literal(literal) => {
                    out = concat(&out, &[text(&literal.value)])?;
                    continue;
                }
                ast::FStringPartRef::FString(fs) => &fs.elements,
            };
            for element in elements {
                let next = match element {
                    InterpolatedStringElement::Literal(literal) => vec![text(&literal.value)],
                    InterpolatedStringElement::Interpolation(field) => {
                        let plain = field.conversion == ast::ConversionFlag::None
                            && field.format_spec.is_none()
                            && field.debug_text.is_none();
                        if !plain {
                            return None;
                        }
                        self.choices(&field.expression, depth)?
                    }
                };
                out = concat(&out, &next)?;
            }
        }
        Some(out)
    }

    /// `value.startswith("text")` or `not value.startswith("text")`, on the looked-up value:
    /// the text, and whether the test holds when the value starts with it.
    fn startswith_test(&mut self, test: &'a Expr) -> Option<(String, bool)> {
        if let Expr::UnaryOp(unary) = test
            && unary.op == ast::UnaryOp::Not
        {
            let (prefix, holds) = self.startswith_test(&unary.operand)?;
            return Some((prefix, !holds));
        }
        let Expr::Call(call) = test else {
            return None;
        };
        let Expr::Attribute(method) = &*call.func else {
            return None;
        };
        let Expr::Name(receiver) = &*method.value else {
            return None;
        };
        let [Expr::StringLiteral(prefix)] = &call.arguments.args[..] else {
            return None;
        };
        let read = method.attr.as_str() == "startswith"
            && call.arguments.keywords.is_empty()
            && !self.is_parameter(receiver.id.as_str())
            && self.is_value(receiver.id.as_str());
        read.then(|| (prefix.value.to_str().to_string(), true))
    }

    fn is_parameter(&self, name: &str) -> bool {
        self.function
            .parameters
            .iter()
            .any(|parameter| parameter.name().as_str() == name)
    }

    /// Whether `name` is a local the function binds once, to a lookup in a module-level dict
    /// (`is_lookup`).
    fn is_value(&mut self, name: &'a str) -> bool {
        if self.is_parameter(name) || self.local.get(name).copied() != Some(1) {
            return false;
        }
        assigned_once(&self.function.body, name).is_some_and(|value| self.is_lookup(value))
    }

    /// Whether `expr` is the argument's one lookup in a module-level dict the function does not
    /// bind: `M.get(key)` with one argument, or `M[key]`. Records the dict and the lookup; false
    /// for a second dict or a second lookup, whose value the walk would not tell apart.
    fn is_lookup(&mut self, expr: &'a Expr) -> bool {
        let map = match expr {
            Expr::Call(call) => match &*call.func {
                Expr::Attribute(method)
                    if method.attr.as_str() == "get"
                        && call.arguments.args.len() == 1
                        && call.arguments.keywords.is_empty()
                        && !call.arguments.args[0].is_starred_expr() =>
                {
                    &*method.value
                }
                _ => return false,
            },
            Expr::Subscript(subscript) => &*subscript.value,
            _ => return false,
        };
        let Expr::Name(map) = map else {
            return false;
        };
        let map = map.id.as_str();
        if self.is_parameter(map) || self.local.contains_key(map) {
            return false;
        }
        let at = expr.range().start();
        if self.map.is_some_and(|seen| seen != map) || self.lookup.is_some_and(|seen| seen != at) {
            return false;
        }
        self.map = Some(map);
        self.lookup = Some(at);
        true
    }
}

fn text(value: &str) -> Choice {
    Choice(
        None,
        vec![Some(Piece::Text {
            s: value.to_string(),
        })],
    )
}

/// Every choice of `left` followed by every choice of `right`; None when either is guarded or
/// there are too many choices or pieces.
fn concat(left: &[Choice], right: &[Choice]) -> Option<Vec<Choice>> {
    let guarded = |choices: &[Choice]| choices.iter().any(|choice| choice.0.is_some());
    if guarded(left) || guarded(right) || left.len() * right.len() > MAX_CHOICES {
        return None;
    }
    let pieces = |choices: &[Choice]| choices.iter().map(|choice| choice.1.len()).sum::<usize>();
    if pieces(left) * right.len() + pieces(right) * left.len() > MAX_PIECES {
        return None;
    }
    let mut out = Vec::new();
    for first in left {
        for second in right {
            let mut pieces = first.1.clone();
            pieces.extend(second.1.iter().cloned());
            out.push(Choice(None, pieces));
        }
    }
    Some(out)
}

/// The value of the one plain assignment `name = value` in a function body, outside the defs
/// and classes in it; None when there is not exactly one.
fn assigned_once<'a>(body: &'a [Stmt], name: &str) -> Option<&'a Expr> {
    let mut found = Assigned {
        name,
        values: Vec::new(),
    };
    found.visit_body(body);
    match found.values[..] {
        [value] => Some(value),
        _ => None,
    }
}

struct Assigned<'a, 'n> {
    name: &'n str,
    values: Vec<&'a Expr>,
}

impl<'a> Visitor<'a> for Assigned<'a, '_> {
    fn visit_stmt(&mut self, stmt: &'a Stmt) {
        match stmt {
            Stmt::FunctionDef(_) | Stmt::ClassDef(_) => return,
            Stmt::Assign(assign) => {
                if let [Expr::Name(target)] = &assign.targets[..]
                    && target.id.as_str() == self.name
                {
                    self.values.push(&assign.value);
                }
            }
            _ => {}
        }
        visitor::walk_stmt(self, stmt);
    }

    fn visit_expr(&mut self, _expr: &'a Expr) {}
}

/// Whether the file keeps the dict `map` as its one module-level assignment of a dict display
/// binds it: the file binds it nowhere else, star-imports nothing, and only reads it.
fn map_kept<'a>(map: &str, suite: &'a [Stmt], defs: &DefTable<'a>) -> bool {
    let binds_dict = |target: &Expr, value: Option<&Expr>| {
        matches!(target, Expr::Name(name) if name.id.as_str() == map)
            && matches!(value, Some(Expr::Dict(_)))
    };
    let displayed = suite.iter().any(|stmt| match stmt {
        Stmt::Assign(assign) => {
            matches!(&assign.targets[..], [target] if binds_dict(target, Some(&assign.value)))
        }
        Stmt::AnnAssign(assign) => binds_dict(&assign.target, assign.value.as_deref()),
        _ => false,
    });
    let (counts, star) = binding_counts(suite, defs);
    if !displayed || star || counts.get(map).copied() != Some(1) {
        return false;
    }
    let mut uses = MapUses {
        map,
        read: HashSet::new(),
        loads: Vec::new(),
        builtins: Vec::new(),
    };
    uses.visit_body(suite);
    let builtins_kept = (uses.builtins.iter()).all(|name| !counts.contains_key(name));
    builtins_kept && uses.loads.iter().all(|at| uses.read.contains(at))
}

/// The loads of a dict's name in a file, and those that only read it.
struct MapUses<'a, 'm> {
    map: &'m str,
    /// Where a use only reads the dict.
    read: HashSet<TextSize>,
    /// Where each use of the name that is no store is (a load, a `del`).
    loads: Vec<TextSize>,
    /// The builtins a read calls on it.
    builtins: Vec<&'a str>,
}

impl MapUses<'_, '_> {
    fn read_at(&mut self, expr: &Expr) {
        if let Expr::Name(name) = expr
            && name.id.as_str() == self.map
            && name.ctx == ExprContext::Load
        {
            self.read.insert(name.range().start());
        }
    }
}

impl<'a> Visitor<'a> for MapUses<'a, '_> {
    fn visit_stmt(&mut self, stmt: &'a Stmt) {
        if let Stmt::For(each) = stmt {
            self.read_at(&each.iter);
        }
        visitor::walk_stmt(self, stmt);
    }

    fn visit_expr(&mut self, expr: &'a Expr) {
        match expr {
            Expr::Name(name) if name.id.as_str() == self.map && name.ctx != ExprContext::Store => {
                self.loads.push(name.range().start());
            }
            Expr::Call(call) => match &*call.func {
                Expr::Attribute(method) if READ_METHODS.contains(&method.attr.as_str()) => {
                    self.read_at(&method.value);
                }
                Expr::Name(callee)
                    if READ_BUILTINS.contains(&callee.id.as_str())
                        && call.arguments.args.len() == 1
                        && call.arguments.keywords.is_empty() =>
                {
                    let before = self.read.len();
                    self.read_at(&call.arguments.args[0]);
                    if self.read.len() > before {
                        self.builtins.push(callee.id.as_str());
                    }
                }
                _ => {}
            },
            Expr::Subscript(subscript) if subscript.ctx == ExprContext::Load => {
                self.read_at(&subscript.value);
            }
            Expr::Compare(compare)
                if matches!(compare.ops[..], [ast::CmpOp::In | ast::CmpOp::NotIn]) =>
            {
                self.read_at(&compare.operands[1]);
            }
            Expr::Starred(starred) if starred.ctx == ExprContext::Load => {
                self.read_at(&starred.value);
            }
            _ => {}
        }
        visitor::walk_expr(self, expr);
    }

    fn visit_comprehension(&mut self, comprehension: &'a ast::Comprehension) {
        self.read_at(&comprehension.iter);
        visitor::walk_comprehension(self, comprehension);
    }
}
