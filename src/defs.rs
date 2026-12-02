//! What the walk needs before it starts: every def with its scope id, the names imports
//! bind, and the names anything stores to.

use crate::config::ExtractConfig;
use crate::source::LineIndex;
use ruff_python_ast::visitor::{self, Visitor};
use ruff_python_ast::{self as ast, AnyParameterRef, Expr, ExprContext, Stmt};
use ruff_text_size::TextSize;
use std::collections::{HashMap, HashSet};

#[derive(Clone, Copy)]
pub(crate) enum DefNode<'a> {
    Func(&'a ast::StmtFunctionDef),
    Class(&'a ast::StmtClassDef),
}

impl DefNode<'_> {
    /// Ruff's range start: the first decorator, or the keyword when there is none.
    fn start(&self) -> TextSize {
        match self {
            DefNode::Func(f) => f.range.start(),
            DefNode::Class(c) => c.range.start(),
        }
    }

    fn end(&self) -> TextSize {
        match self {
            DefNode::Func(f) => f.range.end(),
            DefNode::Class(c) => c.range.end(),
        }
    }
}

impl<'a> DefNode<'a> {
    pub(crate) fn decorators(&self) -> &'a [ast::Decorator] {
        match self {
            DefNode::Func(f) => &f.decorator_list,
            DefNode::Class(c) => &c.decorator_list,
        }
    }

    pub(crate) fn type_params(&self) -> Option<&'a ast::TypeParams> {
        match self {
            DefNode::Func(f) => f.type_params.as_deref(),
            DefNode::Class(c) => c.type_params.as_deref(),
        }
    }

    pub(crate) fn body(&self) -> &'a [Stmt] {
        match self {
            DefNode::Func(f) => &f.body,
            DefNode::Class(c) => &c.body,
        }
    }
}

/// Every parameter with its kind (`po`, `a`, `va`, `ko`, `kw`), in that order.
pub(crate) fn parameter_kinds(
    p: &ast::Parameters,
) -> impl Iterator<Item = (AnyParameterRef<'_>, &'static str)> {
    let with_default =
        |kind: &'static str| move |param| (AnyParameterRef::NonVariadic(param), kind);
    let variadic = |kind: &'static str| move |param| (AnyParameterRef::Variadic(param), kind);
    let po = p.posonlyargs.iter().map(with_default("po"));
    let a = p.args.iter().map(with_default("a"));
    let va = p.vararg.as_deref().map(variadic("va"));
    let ko = p.kwonlyargs.iter().map(with_default("ko"));
    let kw = p.kwarg.as_deref().map(variadic("kw"));
    po.chain(a).chain(va).chain(ko).chain(kw)
}

pub(crate) struct DefEntry<'a> {
    pub node: DefNode<'a>,
    pub parent: i64,
    pub l: i64,
    pub c: i64,
    pub e: i64,
}

/// Every def / async def / class sorted by keyword position. Index = scope id; -1 = module.
pub(crate) struct DefTable<'a> {
    pub entries: Vec<DefEntry<'a>>,
    index: HashMap<u32, usize>,
}

/// An import-bound name: whether it looks like a class, whether it is first-party, whether it
/// binds a hook name under another name (`ExtractConfig::watch_hooks`), and what the first import
/// that binds it imports: the module and, for `from module import member`, the member (`module`
/// is empty for a relative import).
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub(crate) struct Binding<'a> {
    pub class_like: bool,
    pub first_party: bool,
    pub hook_alias: bool,
    pub module: &'a str,
    pub member: &'a str,
}

impl Binding<'_> {
    /// The full name the binding stands for (`sys`, `sys.modules`), or None for a relative import.
    pub(crate) fn origin(&self) -> Option<String> {
        match (self.module, self.member) {
            ("", _) => None,
            (module, "") => Some(module.to_string()),
            (module, member) => Some(format!("{module}.{member}")),
        }
    }
}

/// Bound name -> binding; a name bound twice ORs both flags and keeps the first origin.
/// Shadowing is ignored here: a use site asks whether an import binds the name in its scope
/// (`Walker::import_visible`).
pub(crate) type Bound<'a> = HashMap<&'a str, Binding<'a>>;

fn skip_back_blank(src: &[u8], mut at: usize) -> usize {
    while at > 0 && matches!(src[at - 1], b' ' | b'\t' | b'\x0c' | b'\n' | b'\\') {
        at -= 1;
    }
    at
}

/// Offset of the `def` / `async` / `class` keyword (ruff ranges start at the first decorator).
fn keyword_start(src: &str, node: DefNode) -> TextSize {
    let bytes = src.as_bytes();
    let (name, keyword, is_async) = match node {
        DefNode::Func(f) => (f.name.range.start(), "def", f.is_async),
        DefNode::Class(c) => (c.name.range.start(), "class", false),
    };
    let mut at = skip_back_blank(bytes, name.to_usize()) - keyword.len();
    if is_async {
        at = skip_back_blank(bytes, at) - "async".len();
    }
    TextSize::new(at as u32)
}

/// A body that is an optional docstring plus only `pass` and `...`.
pub(crate) fn is_stub_body(body: &[Stmt]) -> bool {
    let mut rest = body;
    if let Some(Stmt::Expr(e)) = body.first()
        && e.value.is_string_literal_expr()
    {
        rest = &body[1..];
    }
    rest.iter().all(|s| match s {
        Stmt::Pass(_) => true,
        Stmt::Expr(e) => e.value.is_ellipsis_literal_expr(),
        _ => false,
    })
}

/// Statement-level pass: defs with their owner, and import bindings anywhere in the file.
struct Collector<'a, 'c> {
    config: &'c ExtractConfig,
    found: Vec<(DefNode<'a>, Option<u32>)>,
    bound: Bound<'a>,
}

impl<'a> Collector<'a, '_> {
    fn bind(
        &mut self,
        name: &'a str,
        class_like: bool,
        first_party: bool,
        (module, member): (&'a str, &'a str),
    ) {
        let fresh = !self.bound.contains_key(name);
        let old = self.bound.entry(name).or_default();
        old.class_like |= class_like;
        old.first_party |= first_party;
        if fresh {
            old.module = module;
            old.member = member;
        }
    }

    fn bind_hook_alias(&mut self, name: &'a str) {
        self.bound.entry(name).or_default().hook_alias = true;
    }

    fn body(&mut self, body: &'a [Stmt], owner: Option<u32>) {
        for stmt in body {
            self.stmt(stmt, owner);
        }
    }

    fn stmt(&mut self, stmt: &'a Stmt, owner: Option<u32>) {
        match stmt {
            Stmt::FunctionDef(f) => {
                self.found.push((DefNode::Func(f), owner));
                self.body(&f.body, Some(f.range.start().to_u32()));
            }
            Stmt::ClassDef(c) => {
                self.found.push((DefNode::Class(c), owner));
                self.body(&c.body, Some(c.range.start().to_u32()));
            }
            Stmt::Import(i) => {
                for alias in &i.names {
                    let name = alias.name.as_str();
                    let head = name.split('.').next().unwrap_or("");
                    let bound = alias
                        .asname
                        .as_ref()
                        .map_or(head, ruff_python_ast::Identifier::as_str);
                    let first_party = self.config.is_first_party(name);
                    let module = if alias.asname.is_some() { name } else { head };
                    self.bind(bound, false, first_party, (module, ""));
                }
            }
            Stmt::ImportFrom(i) => {
                let module = i
                    .module
                    .as_ref()
                    .map_or("", ruff_python_ast::Identifier::as_str);
                let first_party = i.level > 0 || self.config.is_first_party(module);
                for alias in &i.names {
                    let name = alias.name.as_str();
                    if name == "*" {
                        continue;
                    }
                    let bound = alias
                        .asname
                        .as_ref()
                        .map_or(name, ruff_python_ast::Identifier::as_str);
                    let class_like = name.starts_with(|c: char| c.is_ascii_uppercase());
                    let module = if i.level > 0 { "" } else { module };
                    self.bind(bound, class_like, first_party, (module, name));
                    if bound != name && self.config.is_hook(name) {
                        self.bind_hook_alias(bound);
                    }
                }
            }
            Stmt::If(i) => {
                self.body(&i.body, owner);
                for clause in &i.elif_else_clauses {
                    self.body(&clause.body, owner);
                }
            }
            Stmt::For(f) => {
                self.body(&f.body, owner);
                self.body(&f.orelse, owner);
            }
            Stmt::While(w) => {
                self.body(&w.body, owner);
                self.body(&w.orelse, owner);
            }
            Stmt::With(w) => self.body(&w.body, owner),
            Stmt::Try(t) => {
                self.body(&t.body, owner);
                for h in &t.handlers {
                    let ast::ExceptHandler::ExceptHandler(h) = h;
                    self.body(&h.body, owner);
                }
                self.body(&t.orelse, owner);
                self.body(&t.finalbody, owner);
            }
            Stmt::Match(m) => {
                for case in &m.cases {
                    self.body(&case.body, owner);
                }
            }
            _ => {}
        }
    }
}

impl<'a> DefTable<'a> {
    pub(crate) fn build(
        suite: &'a [Stmt],
        src: &str,
        lines: &LineIndex,
        config: &ExtractConfig,
    ) -> (DefTable<'a>, Bound<'a>) {
        let mut collector = Collector {
            config,
            found: Vec::new(),
            bound: HashMap::new(),
        };
        collector.body(suite, None);
        let mut rows: Vec<(DefNode<'a>, Option<u32>, (i64, i64))> = collector
            .found
            .iter()
            .map(|(node, owner)| (*node, *owner, lines.pos(keyword_start(src, *node))))
            .collect();
        rows.sort_by_key(|row| row.2);
        let index: HashMap<u32, usize> = rows
            .iter()
            .enumerate()
            .map(|(i, row)| (row.0.start().to_u32(), i))
            .collect();
        let entries = rows
            .iter()
            .map(|(node, owner, (l, c))| DefEntry {
                node: *node,
                parent: owner.map_or(-1, |o| index[&o] as i64),
                l: *l,
                c: *c,
                e: lines.line(node.end()),
            })
            .collect();
        (DefTable { entries, index }, collector.bound)
    }

    pub(crate) fn idx(&self, node: DefNode) -> usize {
        self.index[&node.start().to_u32()]
    }

    pub(crate) fn is_class(&self, idx: i64) -> bool {
        idx >= 0 && matches!(self.entries[idx as usize].node, DefNode::Class(_))
    }

    /// The name of the innermost class around scope `idx`, `idx` itself when it is a class: the
    /// class Python mangles private names by.
    pub(crate) fn class_around(&self, mut idx: i64) -> Option<&'a str> {
        while idx != -1 {
            let entry = &self.entries[idx as usize];
            if let DefNode::Class(c) = entry.node {
                return Some(c.name.as_str());
            }
            idx = entry.parent;
        }
        None
    }

    /// `idx`, then each enclosing def, then -1.
    pub(crate) fn ancestry(&self, mut idx: i64) -> Vec<i64> {
        let mut out = vec![idx];
        while idx != -1 {
            idx = self.entries[idx as usize].parent;
            out.push(idx);
        }
        out
    }
}

/// Every name the file stores to anywhere. A local can only be derived from a tracked use
/// when it is assigned, so loads of other names never need a use-site row.
pub(crate) fn stored_names(suite: &[Stmt]) -> HashSet<&str> {
    let mut collector = StoredNames::default();
    collector.visit_body(suite);
    collector.names
}

/// What a file does to names it may resolve through: the heads of every attribute it stores or
/// deletes (`copy.copy = f`, `builtins.sorted = f`, `del copy.copy`), of every `__dict__` or
/// `__globals__` it writes into (`copy.__dict__["copy"] = f`), and of what it hands to `setattr`
/// or `delattr`; the names it stores an item into (`items`: `_d["print"] = f`, where `_d` may be
/// a module's `__dict__`); whether it uses `__builtins__` at all; and whether it stores into an
/// object it reaches by no name (`__import__("copy").copy = f`, `setattr(f(), ...)`) or
/// through `__self__` or `__globals__` (`len.__self__.print = f`, `f.__globals__["x"] = g`),
/// which may be any module. A reader or a loader reached through such a name, or through any
/// name after the last, is no longer the one its import names.
#[derive(Default)]
pub(crate) struct Patched<'a> {
    pub heads: HashSet<&'a str>,
    pub items: HashSet<&'a str>,
    pub builtins: bool,
}

pub(crate) fn patched_names(suite: &[Stmt]) -> Patched<'_> {
    let mut collector = Patched::default();
    collector.visit_body(suite);
    collector
}

impl<'a> Patched<'a> {
    /// The head of what a store reaches into: a name, through attributes, subscripts and
    /// `__dict__`; anything else reaches an object by no name (`builtins`: every name may be
    /// patched).
    fn store_into(&mut self, mut value: &'a Expr) {
        loop {
            match value {
                Expr::Attribute(inner)
                    if matches!(inner.attr.as_str(), "__self__" | "__globals__") =>
                {
                    self.builtins = true;
                    return;
                }
                Expr::Attribute(inner) => value = &inner.value,
                Expr::Subscript(inner) => value = &inner.value,
                Expr::Name(head) => {
                    self.heads.insert(head.id.as_str());
                    return;
                }
                _ => {
                    self.builtins = true;
                    return;
                }
            }
        }
    }
}

impl<'a> Visitor<'a> for Patched<'a> {
    fn visit_expr(&mut self, expr: &'a Expr) {
        match expr {
            Expr::Attribute(attribute) if attribute.ctx != ExprContext::Load => {
                self.store_into(&attribute.value);
            }
            Expr::Subscript(subscript) if subscript.ctx != ExprContext::Load => {
                match &*subscript.value {
                    Expr::Attribute(dict) if dict.attr.as_str() == "__dict__" => {
                        self.store_into(&dict.value);
                    }
                    Expr::Attribute(dict) if dict.attr.as_str() == "__globals__" => {
                        self.builtins = true;
                    }
                    Expr::Name(name) => {
                        self.items.insert(name.id.as_str());
                    }
                    _ => {}
                }
            }
            Expr::Call(call) => {
                let patch = matches!(&*call.func, Expr::Name(f)
                    if matches!(f.id.as_str(), "setattr" | "delattr"));
                if patch && let Some(target) = call.arguments.args.first() {
                    self.store_into(target);
                }
            }
            Expr::Name(name) if name.id.as_str() == "__builtins__" => self.builtins = true,
            _ => {}
        }
        visitor::walk_expr(self, expr);
    }
}

#[derive(Default)]
struct StoredNames<'a> {
    names: HashSet<&'a str>,
}

impl<'a> Visitor<'a> for StoredNames<'a> {
    fn visit_expr(&mut self, expr: &'a Expr) {
        if let Expr::Name(name) = expr
            && name.ctx == ExprContext::Store
        {
            self.names.insert(name.id.as_str());
        }
        visitor::walk_expr(self, expr);
    }
}
