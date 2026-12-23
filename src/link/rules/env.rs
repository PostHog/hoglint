//! Endpoints and the selector environment of one edge, and the label environment a field's
//! domain reads.

use super::conflicts::{Conflict, Met};
use super::labels::{Cell, FieldKind, Namespace};
use super::selector::{EdgeField, EndField, EntityField, Ref, Resolve, evaluate};
use super::strings::{RuleStrings, Strings};
use super::symbols::SymbolFacts;
use super::value::{Truth, Value, any_of, split_list};
use super::{Handed, Rules, longest_module, name_owner};
use crate::link::Link;
use crate::link::intern::{EMPTY, Sid};
use crate::link::resolve::Ent;
use crate::link::scope::Res;
use std::borrow::Cow;
use std::cell::Cell as Flag;

/// A rule's view of an edge's destination.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Role {
    Origin,
    Surface,
    Via,
}

/// The dotted name of an endpoint's symbol: none, one interned name, or a module and a name
/// inside it.
#[derive(Clone, Copy, PartialEq, Eq, Debug, Hash)]
pub enum Symbol {
    None,
    Name(Sid),
    Inside(Sid, Sid),
}

/// One end of an edge as a rule judges it (`rules.base.Endpoint`).
#[derive(Clone, Copy, Debug)]
pub struct Endpoint<'a> {
    pub module: Option<Sid>,
    /// The module's place among the graph's modules; None outside the graph.
    pub at: Option<u32>,
    pub symbol: Symbol,
    pub path: Option<&'a str>,
    pub external: Option<&'a str>,
    pub unresolved: bool,
    pub scope: &'a str,
}

/// The edge attr that lists, comma-separated, the attrs its producer could not tell
/// (`model.UNKNOWN_ATTRS`).
pub const UNKNOWN_ATTRS: &str = "unknown";

const UNRESOLVED: Endpoint<'static> = Endpoint {
    module: None,
    at: None,
    symbol: Symbol::None,
    path: None,
    external: None,
    unresolved: true,
    scope: "",
};

/// The endpoint `from` reads no destination of: every `dst.*` field is unknown, as `ModuleEnv`
/// answers it.
const NO_DESTINATION: Endpoint<'static> = Endpoint {
    module: None,
    at: None,
    symbol: Symbol::None,
    path: None,
    external: None,
    unresolved: true,
    scope: "",
};

/// The link and the run's tables, which every environment reads, and the strings it reads
/// them with: the rules' own over the link's (`RuleStrings`).
#[derive(Clone, Copy)]
pub(crate) struct Cx<'a> {
    pub(crate) link: &'a Link,
    pub(crate) rules: &'a Rules,
    pub(crate) strings: &'a RuleStrings,
    /// The conflicts this call meets (`conflicts::Met`).
    pub(crate) met: &'a Met,
}

fn head(name: &str) -> &str {
    name.split('.').next().unwrap_or(name)
}

/// The last dotted part of a name (`str.rpartition(".")[2]`).
pub fn last_part(name: &str) -> &str {
    name.rsplit('.').next().unwrap_or(name)
}

/// The first dotted part of a symbol's name: an external endpoint's package.
fn head_owned<'a>(cx: &Cx<'a>, name: Symbol) -> &'a str {
    match name {
        Symbol::None => "",
        Symbol::Name(sid) | Symbol::Inside(sid, _) => head(cx.text(sid)),
    }
}

impl<'a> Cx<'a> {
    /// The link's strings and the rules' own, as one table.
    pub(crate) fn it(&self) -> Strings<'a> {
        self.strings.with(&self.link.core.it)
    }

    pub(crate) fn text(&self, sid: Sid) -> &'a str {
        self.it().s(sid)
    }

    pub(crate) fn symbol_text(&self, symbol: Symbol) -> Option<Cow<'a, str>> {
        match symbol {
            Symbol::None => None,
            Symbol::Name(name) => Some(Cow::Borrowed(self.text(name))),
            Symbol::Inside(module, name) => Some(Cow::Owned(format!(
                "{}.{}",
                self.text(module),
                self.text(name)
            ))),
        }
    }

    /// The graph module of `module`, if it is one.
    pub(crate) fn module_at(&self, module: Sid) -> Option<u32> {
        self.rules.module_at.get(&module).copied()
    }

    /// The graph module named `name` and its place, if it is one.
    pub(crate) fn module_named(&self, name: &str) -> Option<(Sid, u32)> {
        let sid = self.it().get(name)?;
        self.module_at(sid).map(|at| (sid, at))
    }

    /// The longest dotted prefix of `name` that is a graph module (`GraphIndex.find_module`).
    pub(crate) fn module_of_symbol(&self, name: &str) -> Option<(Sid, u32)> {
        longest_module(self.it(), &self.rules.module_at, name)
    }

    /// The longest dotted prefix of a first-party name that is a graph module or a directory
    /// without `__init__.py`, a directory two graph modules place apart included
    ///, with the graph module's place.
    fn name_owner(&self, name: &str) -> Option<(Sid, Option<u32>)> {
        let rules = self.rules;
        name_owner(self.it(), &rules.module_at, &rules.directory_ids, name)
    }

    pub(crate) fn path_at(&self, at: Option<u32>) -> Option<&'a str> {
        at.map(|at| self.rules.module_path(self.link, at))
    }

    /// The namespace directory a module outside the graph names, if it names one.
    fn namespace(&self, module: Option<Sid>, at: Option<u32>) -> Option<&'a Namespace> {
        if at.is_some() {
            return None;
        }
        let rules: &'a Rules = self.rules;
        rules.labels.namespaces.get(self.text(module?))
    }

    /// What stands for a directory without `__init__.py` an endpoint names: each module file
    /// directly inside it, else the directory itself with a trailing slash. None for an endpoint
    /// that names no such directory.
    pub(crate) fn namespace_files(&self, endpoint: &Endpoint<'a>) -> Option<Vec<String>> {
        if endpoint.external.is_some() {
            return None;
        }
        let found = self.namespace(endpoint.module, endpoint.at)?;
        Some(found.files(|at| self.rules.module_path(self.link, at)))
    }

    /// Whether an endpoint names a dotted name two directories without `__init__.py` hold.
    pub(crate) fn namespace_clash(&self, endpoint: &Endpoint<'a>) -> bool {
        endpoint.module.is_some_and(|module| {
            self.rules
                .labels
                .namespace_clashes
                .contains(self.text(module))
        })
    }

    /// A field's label on the namespace directory a module outside the graph names.
    fn namespace_label(
        &self,
        module: Option<Sid>,
        at: Option<u32>,
        field: usize,
    ) -> Option<&'a Cell> {
        self.namespace(module, at)
            .and_then(|found| found.labels[field].as_ref())
    }

    /// The path that labels a module: its file, or the directory of a
    /// namespace package.
    fn labelled_path(&self, module: Option<Sid>, at: Option<u32>) -> Option<&'a str> {
        self.path_at(at)
            .or_else(|| self.namespace(module, at).map(|found| found.path.as_str()))
    }

    /// The `src` endpoint of edge `id`.
    pub(crate) fn src_endpoint(&self, id: u32) -> Endpoint<'a> {
        let (module, scope) = self.link.site_of(id);
        let at = self.module_at(module);
        let scope_text = self.text(scope);
        let scoped = scope != EMPTY && scope != self.link.settings.module_scope;
        let site_path = self.link.path_of_edge(id);
        let path = if site_path.is_empty() {
            self.path_at(at)
        } else {
            Some(site_path)
        };
        Endpoint {
            module: Some(module),
            at,
            symbol: if scoped {
                Symbol::Inside(module, scope)
            } else {
                Symbol::None
            },
            path,
            external: None,
            unresolved: false,
            scope: if scoped { scope_text } else { "" },
        }
    }

    /// The endpoint a first-party name inside a module is, as an edge's origin would be.
    pub(crate) fn entity_endpoint(&self, ent: Ent) -> Endpoint<'a> {
        let at = self.module_at(ent.m);
        Endpoint {
            module: Some(ent.m),
            at,
            symbol: Symbol::Inside(ent.m, ent.s),
            path: self.path_at(at),
            external: None,
            unresolved: false,
            scope: "",
        }
    }

    /// The endpoint a module alone is.
    pub(crate) fn module_endpoint(&self, module: Sid) -> Endpoint<'a> {
        let at = self.module_at(module);
        Endpoint {
            module: Some(module),
            at,
            symbol: Symbol::None,
            path: self.path_at(at),
            external: None,
            unresolved: false,
            scope: "",
        }
    }

    /// The environment of a module on its own, with no edge and no destination.
    pub(crate) fn module_env(&self, module: Sid) -> Env<'a> {
        Env::new(*self, None, self.module_endpoint(module), NO_DESTINATION)
    }

    /// The endpoint a dotted name is.
    fn symbol_endpoint(&self, name: Symbol, external: bool) -> Endpoint<'a> {
        let text = self.symbol_text(name).unwrap_or_default();
        if external {
            let found = self.module_of_symbol(&text);
            let module = match found {
                Some((module, _)) => Some(module),
                None => match name {
                    Symbol::Name(sid) => Some(sid),
                    _ => self.it().get(&text),
                },
            };
            let at = found.map(|(_, at)| at);
            return Endpoint {
                module,
                at,
                symbol: name,
                path: self.path_at(at),
                external: Some(head_owned(self, name)),
                unresolved: false,
                scope: "",
            };
        }
        let Some((module, at)) = self.name_owner(&text) else {
            return Endpoint {
                symbol: name,
                ..UNRESOLVED
            };
        };
        Endpoint {
            module: Some(module),
            at,
            symbol: if self.text(module) == text {
                Symbol::None
            } else {
                name
            },
            path: self.path_at(at),
            external: None,
            unresolved: false,
            scope: "",
        }
    }

    /// The `dst` endpoints of edge `id` as `role` reads them.
    pub(crate) fn dst_endpoints(&self, id: u32, role: Role, out: &mut Vec<Endpoint<'a>>) {
        out.clear();
        let edges = &self.link.edges;
        let (res, surface) = (edges.res_of(id), edges.surface_of(id));
        match role {
            Role::Via => {
                for hop in edges.via_of_id(id) {
                    let name = if hop.s == EMPTY {
                        Symbol::Name(hop.m)
                    } else {
                        Symbol::Inside(hop.m, hop.s)
                    };
                    out.push(self.symbol_endpoint(name, false));
                }
            }
            // A name the code writes through a module of the graph is that module's, though it
            // resolves to library code: the code depends on the module binding it.
            Role::Surface => {
                let external =
                    res == Res::External && self.name_owner(self.text(surface)).is_none();
                out.push(self.symbol_endpoint(Symbol::Name(surface), external));
            }
            Role::Origin => {
                let targets = edges.targets_of(id);
                if res == Res::Unresolved || targets.is_empty() {
                    out.push(Endpoint {
                        symbol: Symbol::Name(surface),
                        ..UNRESOLVED
                    });
                    return;
                }
                let external = res == Res::External;
                for target in targets {
                    let at = self.module_at(target.m);
                    let named = if target.s == EMPTY {
                        Symbol::Name(target.m)
                    } else {
                        Symbol::Inside(target.m, target.s)
                    };
                    out.push(Endpoint {
                        module: Some(target.m),
                        at,
                        symbol: if external || target.s != EMPTY {
                            named
                        } else {
                            Symbol::None
                        },
                        path: self.path_at(at),
                        external: external.then(|| head(self.text(target.m))),
                        unresolved: false,
                        scope: "",
                    });
                }
            }
        }
    }

    /// Whether the edge has `src.*`/`dst.*` attrs.
    pub(crate) fn has_endpoint_attrs(&self, id: u32) -> bool {
        if self.rules.delta.is_some() {
            return self.link.edges.attrs_with(id).any(|&(key, _)| {
                let name = self.text(key);
                name.starts_with("src.") || name.starts_with("dst.")
            });
        }
        let keys = &self.rules.endpoint_keys;
        !keys.is_empty()
            && self
                .link
                .edges
                .attrs_with(id)
                .any(|(key, _)| keys.contains(key))
    }

    pub(crate) fn attr(&self, id: u32, name: Option<Sid>) -> &'a str {
        attr_sid(self.link, id, name).map_or("", |value| self.text(value))
    }

    /// Whether the producer could not tell attr `name` of edge `id`: it names it in the edge's
    /// `unknown` attr (`Edge.attr_unknown`).
    pub(crate) fn attr_unknown(&self, id: u32, name: Option<Sid>) -> bool {
        let Some(name) = name else {
            return false;
        };
        let listed = self.attr(id, Some(self.rules.unknown_attr));
        let name = self.text(name);
        listed.split(',').any(|found| found == name)
    }

    pub(crate) fn cell(&self, cell: &'a Cell) -> Value<'a> {
        match cell {
            Cell::Unknown => Value::Unknown,
            Cell::None => Value::None,
            Cell::Text(text) => Value::text(text),
            Cell::Bool(flag) => Value::Bool(*flag),
            Cell::Set(items) => Value::Set(items.iter().map(AsRef::as_ref).collect()),
            Cell::Zone(code) => Value::Zone(&self.rules.labels.zones.infos[*code as usize]),
        }
    }

    /// The symbol's kind from [kinds].
    pub(crate) fn kind(&self, symbol: &str, first_party: bool) -> Value<'a> {
        let rules = self.rules;
        if let Some(kinds) = rules.kind_sets.get(symbol) {
            return match kinds.as_slice() {
                [one] => Value::text(&rules.kind_names[*one]),
                _ => Value::Unknown,
            };
        }
        let without_facts =
            first_party && !rules.kind_names.is_empty() && !SymbolFacts::has(self.link, symbol);
        if rules.kind_sets.uncertain(symbol) || without_facts {
            return Value::Unknown;
        }
        Value::None
    }

    /// The zones, each with its ancestors, of the modules whose names a module hands out by import;
    /// unknown when one of those zones cannot be told.
    pub(crate) fn handout_zones(&self, module: Option<Sid>) -> Value<'a> {
        let rules = self.rules;
        let Some(found) = module.and_then(|module| rules.handed.get(&module)) else {
            return Value::None;
        };
        let Some(field) = rules.zone_field else {
            return Value::None;
        };
        let from = match found {
            Handed::Unknown => return Value::Unknown,
            Handed::From(from) => from,
        };
        let mut names: Vec<&'a str> = Vec::new();
        for &(module, at) in from {
            match self.field_value(field, Some(module), at, None) {
                Value::Unknown => return Value::Unknown,
                Value::Zone(zone) => names.extend(zone.chain.iter().map(String::as_str)),
                _ => {}
            }
        }
        names.sort_unstable();
        names.dedup();
        Value::Set(names)
    }

    /// Whether an export's `within` holds a module: a graph module by its file, a
    /// directory without `__init__.py` by the path that labels it; none for a module with neither.
    pub(crate) fn door(&self, module: Option<Sid>, at: Option<u32>) -> Value<'a> {
        let rules = self.rules;
        if let Some(at) = at {
            return Value::Bool(rules.labels.door_of[at as usize]);
        }
        match self.namespace(module, at) {
            Some(found) => {
                Value::Bool(rules.exports.iter().any(|export| export.holds(&found.path)))
            }
            None => Value::None,
        }
    }

    /// Whether discovery excludes a graph module: its file has no scope, since only analyzed files
    /// get one. None outside the graph (a third-party module, a directory without `__init__.py`).
    pub(crate) fn excluded(&self, at: Option<u32>) -> Value<'a> {
        let Some(at) = at else {
            return Value::None;
        };
        let file = self.rules.module_file(at);
        Value::Bool(!self.link.scope_of_file.contains_key(&file))
    }

    /// The context of a graph module's own code, from its path; none outside the graph.
    pub(crate) fn module_context(&self, at: Option<u32>) -> Value<'a> {
        let Some(at) = at else {
            return Value::None;
        };
        let file = self.rules.module_file(at);
        Value::Contexts(self.link.file_contexts[file as usize])
    }

    /// The registry whose declared loader is `symbol`, else none.
    fn registry_loader(&self, symbol: Symbol) -> Value<'a> {
        let Some(text) = self.symbol_text(symbol) else {
            return Value::None;
        };
        let registries = &self.rules.labels.registries;
        match registries.iter().find(|registry| registry.loader == *text) {
            Some(registry) => Value::text(&registry.name),
            None => Value::None,
        }
    }

    /// The registry of a graph module, and its lifecycle.
    fn registry(&self, at: Option<u32>, lifecycle: bool) -> Value<'a> {
        let Some(found) = at.and_then(|at| self.rules.labels.registry_of[at as usize]) else {
            return Value::None;
        };
        let registry = &self.rules.labels.registries[found as usize];
        if lifecycle {
            Value::text_or_none(&registry.lifecycle)
        } else {
            Value::text(&registry.name)
        }
    }

    /// A field's value on a module and, for a symbol field, the symbol.
    pub(crate) fn field_value(
        &self,
        field: usize,
        module: Option<Sid>,
        at: Option<u32>,
        symbol: Option<&str>,
    ) -> Value<'a> {
        let rules = self.rules;
        let spec = &rules.labels.fields[field];
        if !spec.on_symbol {
            if let Some(at) = at {
                rules.read_module_field(self.met, field, at);
                return self.cell(&rules.values[field][at as usize]);
            }
            if let Some(label) = self.namespace_label(module, at, field) {
                return self.cell(label);
            }
            if rules.labels.failed[field] {
                return Value::Unknown;
            }
            return self.domain_value(field, module, at, None);
        }
        let Some(symbol) = symbol else {
            return Value::None;
        };
        if let Some(label) = rules.symbol_label(*self, symbol, field) {
            return label;
        }
        let fact = SymbolFacts::fact(self.link, symbol, &spec.name);
        if !fact.is_empty() {
            return Value::text(fact);
        }
        if rules.labels.failed[field] {
            return Value::Unknown;
        }
        self.domain_value(field, module, at, Some(symbol))
    }

    /// A field with no label: unknown inside its domain, else none.
    pub(crate) fn domain_value(
        &self,
        field: usize,
        module: Option<Sid>,
        at: Option<u32>,
        symbol: Option<&str>,
    ) -> Value<'a> {
        let (value, read) = self.domain_value_read(field, module, at, symbol);
        if let (true, Some(at)) = (read, at) {
            self.met.meet(Conflict::Provided(at));
        }
        value
    }

    /// `domain_value`, and whether the domain read provider labels of the module that are set
    /// two ways.
    pub(crate) fn domain_value_read(
        &self,
        field: usize,
        module: Option<Sid>,
        at: Option<u32>,
        symbol: Option<&str>,
    ) -> (Value<'a>, bool) {
        let Some(domain) = &self.rules.labels.fields[field].domain else {
            return (Value::None, false);
        };
        let mut read = false;
        let inside = if domain.everywhere {
            true
        } else if let Some(selector) = &domain.selector {
            let env = LabelEnv {
                cx: *self,
                module,
                at,
                symbol,
                read_conflict: Flag::new(false),
            };
            let inside = evaluate(selector, &env) == Truth::True;
            read = env.read_conflict.get();
            inside
        } else {
            self.labelled_path(module, at)
                .is_some_and(|path| domain.globs.iter().any(|glob| glob.is_match(path)))
        };
        (if inside { Value::Unknown } else { Value::None }, read)
    }
}

/// The top-level symbol that carries symbol labels.
fn label_symbol<'s>(module: &str, symbol: &'s str) -> Cow<'s, str> {
    let Some(rest) = symbol
        .strip_prefix(module)
        .and_then(|rest| rest.strip_prefix('.'))
    else {
        return Cow::Borrowed(symbol);
    };
    Cow::Owned(format!("{module}.{}", head(rest)))
}

/// The environment of one edge and one destination. With no edge it is the environment of two
/// endpoints: edge fields are unknown.
#[derive(Clone, Copy)]
pub(crate) struct Env<'a> {
    pub cx: Cx<'a>,
    pub edge: Option<u32>,
    pub src: Endpoint<'a>,
    pub dst: Endpoint<'a>,
    /// Whether the edge has `src.*`/`dst.*` attrs, which override its endpoints' labels.
    pub attrs: bool,
    /// (shape, shape detail) a primitive sets for itself in place of the edge's (use-shape's
    /// flow shape).
    pub shape: Option<(&'a str, &'a str)>,
    /// The module between the surface and the origin that `via.*` reads; none outside a coverage
    /// rule's edge cover, or when the name passes no such module.
    pub via: Option<Endpoint<'a>>,
}

impl<'a> Resolve<'a> for Env<'a> {
    fn resolve(&self, field: Ref) -> Value<'a> {
        match field {
            Ref::Edge(field) => match self.edge {
                Some(id) => self.edge_value(id, field),
                None => Value::Unknown,
            },
            Ref::Src(field) => self.endpoint_value(&self.src, field),
            Ref::Dst(field) => self.endpoint_value(&self.dst, field),
            Ref::Surface(field) => self.surface_value(field),
            Ref::Via(field) => match &self.via {
                Some(hop) => self.endpoint_value(hop, field),
                None => Value::None,
            },
            Ref::Entity(_) | Ref::Unknown => Value::Unknown,
        }
    }
}

impl<'a> Env<'a> {
    pub(crate) fn new(
        cx: Cx<'a>,
        edge: Option<u32>,
        src: Endpoint<'a>,
        dst: Endpoint<'a>,
    ) -> Env<'a> {
        let attrs = edge.is_some_and(|id| cx.has_endpoint_attrs(id));
        Env {
            cx,
            edge,
            src,
            dst,
            attrs,
            shape: None,
            via: None,
        }
    }

    /// The edge's (shape, shape detail), or the ones the primitive set.
    pub(crate) fn shape_of(&self, id: u32) -> (&'a str, &'a str) {
        if let Some(shape) = self.shape {
            return shape;
        }
        let (shape, detail) = self.cx.link.edges.shape_of(id);
        (self.cx.text(shape), self.cx.text(detail))
    }

    fn edge_value(&self, id: u32, field: EdgeField) -> Value<'a> {
        let cx = self.cx;
        let edges = &cx.link.edges;
        let text = |sid: Sid| Value::text_or_none(cx.text(sid));
        match field {
            EdgeField::Kind => text(edges.kind_of(id)),
            EdgeField::Shape => Value::text_or_none(self.shape_of(id).0),
            EdgeField::Use => text(edges.use_of(id)),
            EdgeField::Resolution => Value::text(edges.res_of(id).name()),
            EdgeField::Surface => text(edges.surface_of(id)),
            EdgeField::Producer => text(edges.producer_of(id)),
            EdgeField::Context => Value::Contexts(edges.seen_ctx(id)),
            EdgeField::Ordinal => Value::Text(Cow::Owned(cx.rules.ordinal(id).to_string())),
            EdgeField::Label => self.label(id),
            EdgeField::Attr(name) => match cx.attr(id, name) {
                "" if cx.attr_unknown(id, name) => Value::Unknown,
                raw => Value::text_or_none(raw),
            },
        }
    }

    /// The edge's label: `unresolved-<kind>` for an unresolved destination, else its shape and
    /// shape detail, else its kind.
    fn label(&self, id: u32) -> Value<'a> {
        let cx = self.cx;
        let edges = &cx.link.edges;
        let kind = cx.text(edges.kind_of(id));
        if self.dst.unresolved {
            return Value::Text(Cow::Owned(format!("unresolved-{kind}")));
        }
        let (shape, detail) = self.shape_of(id);
        if shape.is_empty() {
            return Value::text_or_none(kind);
        }
        if detail.is_empty() {
            return Value::text(shape);
        }
        Value::Text(Cow::Owned(format!("{shape}({detail})")))
    }

    /// A field of the module the code named, whatever endpoint `dst` reads; unknown with no edge.
    fn surface_value(&self, field: EndField) -> Value<'a> {
        let Some(id) = self.edge else {
            return Value::Unknown;
        };
        let mut found = Vec::new();
        self.cx.dst_endpoints(id, Role::Surface, &mut found);
        match found.first() {
            Some(surface) => self.endpoint_value(surface, field),
            None => Value::Unknown,
        }
    }

    fn endpoint_value(&self, endpoint: &Endpoint<'a>, field: EndField) -> Value<'a> {
        if let Some(id) = self.edge {
            match field {
                EndField::Context => return Value::Contexts(self.cx.link.edges.seen_ctx(id)),
                EndField::Exported if endpoint.unresolved => return Value::Unknown,
                EndField::Exported => return self.exported(endpoint),
                _ => {}
            }
        }
        self.read_endpoint(endpoint, field)
    }

    /// The endpoint answers what it knows better than its module, then labels.
    pub(super) fn read_endpoint(&self, endpoint: &Endpoint<'a>, field: EndField) -> Value<'a> {
        let cx = self.cx;
        if field == EndField::Symbol {
            return match cx
                .symbol_text(endpoint.symbol)
                .filter(|symbol| !symbol.is_empty())
            {
                Some(symbol) => Value::Text(symbol),
                None => match endpoint.module.map(|module| cx.text(module)) {
                    Some(module) if !module.is_empty() => Value::text(module),
                    _ => Value::Unknown,
                },
            };
        }
        if endpoint.unresolved {
            return Value::Unknown;
        }
        let module = endpoint.module.map(|module| cx.text(module));
        match field {
            EndField::Module | EndField::Subject => module.map_or(Value::None, Value::text_or_none),
            EndField::Path => endpoint.path.map_or(Value::None, Value::text_or_none),
            EndField::Scope => Value::text_or_none(endpoint.scope),
            EndField::Name => match cx.symbol_text(endpoint.symbol) {
                Some(symbol) if !symbol.is_empty() => Value::Text(last_name(symbol)),
                _ => match module {
                    Some(module) if !module.is_empty() => Value::text(last_part(module)),
                    _ => Value::None,
                },
            },
            EndField::External => endpoint.external.map_or(Value::None, Value::text_or_none),
            EndField::Kind => match cx.symbol_text(endpoint.symbol) {
                Some(symbol) => cx.kind(&symbol, endpoint.external.is_none()),
                None => Value::None,
            },
            EndField::Decl => match cx.symbol_text(endpoint.symbol) {
                Some(symbol) => Value::text_or_none(SymbolFacts::decl(cx.link, &symbol)),
                None => Value::None,
            },
            EndField::Registry => cx.registry(endpoint.at, false),
            EndField::Lifecycle => cx.registry(endpoint.at, true),
            EndField::RegistryLoader => cx.registry_loader(endpoint.symbol),
            EndField::HandoutZones => cx.handout_zones(endpoint.module),
            EndField::Door => cx.door(endpoint.module, endpoint.at),
            EndField::Excluded => cx.excluded(endpoint.at),
            EndField::ModuleContext => cx.module_context(endpoint.at),
            EndField::Field(at, attr) => self.declared(endpoint, at, attr),
            EndField::Undeclared(attr) => match self.own_attr(attr) {
                "" => Value::Unknown,
                raw => Value::text(raw),
            },
            // With no edge to read them from, these are unknown.
            EndField::Context | EndField::Exported => Value::Unknown,
            EndField::Symbol => unreachable!("answered above"),
        }
    }

    fn own_attr(&self, attr: Option<Sid>) -> &'a str {
        match self.edge {
            Some(id) if self.attrs => self.cx.attr(id, attr),
            _ => "",
        }
    }

    fn declared(&self, endpoint: &Endpoint<'a>, field: usize, attr: Option<Sid>) -> Value<'a> {
        let cx = self.cx;
        let spec = &cx.rules.labels.fields[field];
        let raw = self.own_attr(attr);
        if !raw.is_empty() {
            return if spec.kind == FieldKind::Set {
                Value::Set(split_list(raw))
            } else {
                Value::text(raw)
            };
        }
        if endpoint.external.is_some() {
            return Value::None;
        }
        let symbol = if spec.on_symbol {
            cx.symbol_text(endpoint.symbol)
                .map(|symbol| match endpoint.module {
                    Some(module) => label_symbol(cx.text(module), &symbol).into_owned(),
                    None => symbol.into_owned(),
                })
        } else {
            None
        };
        cx.field_value(field, endpoint.module, endpoint.at, symbol.as_deref())
    }

    /// Whether a module hands out the name a symbol in it is bound by. A name it does not bind by
    /// import is its own definition; one it imports and keeps to itself is no part of what it
    /// exports, unknown when its `__all__` cannot be read.
    pub(super) fn hands_out(&self, endpoint: &Endpoint<'a>) -> Truth {
        let cx = self.cx;
        let Some(module) = endpoint.module else {
            return Truth::True;
        };
        let Some(found) = cx.link.hand_outs.get(&module) else {
            return Truth::True;
        };
        let Some(symbol) = cx.symbol_text(endpoint.symbol) else {
            return Truth::True;
        };
        let Some(rest) = symbol
            .strip_prefix(cx.text(module))
            .and_then(|rest| rest.strip_prefix('.'))
        else {
            return Truth::True;
        };
        let name = rest.split('.').next().unwrap_or(rest);
        let kept = cx
            .link
            .core
            .it
            .get(name)
            .is_some_and(|name| found.kept.contains(&name));
        match (kept, found.unread) {
            (false, _) => Truth::True,
            (true, true) => Truth::Unknown,
            (true, false) => Truth::False,
        }
    }

    /// Whether an export hands the endpoint to this environment's source: `exported` holds.
    pub(crate) fn hands_to_source(&self, endpoint: &Endpoint<'a>) -> bool {
        matches!(self.exported(endpoint), Value::Bool(true))
    }

    /// Each export that holds the endpoint, with its audience read through this environment;
    /// uncached.
    fn exported(&self, endpoint: &Endpoint<'a>) -> Value<'a> {
        if endpoint.external.is_some() {
            return Value::None;
        }
        let cx = self.cx;
        let Some(at) = endpoint.at else {
            return Value::Unknown;
        };
        match self.hands_out(endpoint) {
            Truth::True => {}
            Truth::False => return self.kept_origin_exported(endpoint),
            Truth::Unknown => return Value::Unknown,
        }
        let bits = cx.rules.labels.exports_of[at as usize];
        let symbol = cx.symbol_text(endpoint.symbol);
        let mut results = Vec::new();
        for (index, export) in cx.rules.exports.iter().enumerate() {
            if bits & (1 << index) == 0 {
                continue;
            }
            let mut truth = cx.rules.export_member(cx.link, export, symbol.as_deref());
            if truth == Truth::False {
                continue;
            }
            if truth == Truth::True
                && let Some(audience) = &export.audience
            {
                truth = evaluate(audience, self);
            }
            results.push(truth);
        }
        match any_of(results) {
            Truth::Unknown => Value::Unknown,
            truth => Value::Bool(truth == Truth::True),
        }
    }
}

impl<'a> Env<'a> {
    /// A name an export module keeps to itself is still exported when the same export, under the
    /// same root, hands out its origin (an export module's kept import of the export's own enum):
    /// the importer names a name of the door it uses. Else it is not exported.
    fn kept_origin_exported(&self, endpoint: &Endpoint<'a>) -> Value<'a> {
        let cx = self.cx;
        let (Some(id), Some(path)) = (self.edge, endpoint.path) else {
            return Value::Bool(false);
        };
        let mut origins = Vec::new();
        cx.dst_endpoints(id, Role::Origin, &mut origins);
        if origins.is_empty() {
            return Value::Bool(false);
        }
        for origin in &origins {
            let Some(origin_path) = origin.path.filter(|_| !origin.unresolved) else {
                return Value::Bool(false);
            };
            let same_door = cx.rules.exports.iter().any(|export| {
                let root = export.covered_root(path);
                root.is_some() && root == export.covered_root(origin_path)
            });
            if !same_door {
                return Value::Bool(false);
            }
            // An origin its own module keeps is no hand-out: asking `exported` of it would ask
            // this again with the same edge's origins, without end (an export that rebinds an
            // imported name to itself, `WORKFLOWS = WORKFLOWS`).
            match self.hands_out(origin) {
                Truth::True => {}
                Truth::False => return Value::Bool(false),
                Truth::Unknown => return Value::Unknown,
            }
            match self.exported(origin) {
                Value::Bool(true) => {}
                Value::Unknown => return Value::Unknown,
                _ => return Value::Bool(false),
            }
        }
        Value::Bool(true)
    }
}

fn last_name(text: Cow<'_, str>) -> Cow<'_, str> {
    match text {
        Cow::Borrowed(text) => Cow::Borrowed(last_part(text)),
        Cow::Owned(text) => Cow::Owned(last_part(&text).to_string()),
    }
}

/// What a field's domain reads: builtins of the entity, and the
/// labels of other fields, with no domain.
pub(crate) struct LabelEnv<'a, 's> {
    pub(crate) cx: Cx<'a>,
    pub module: Option<Sid>,
    pub at: Option<u32>,
    pub symbol: Option<&'s str>,
    /// Whether it read provider labels of its module that are set two ways.
    pub read_conflict: Flag<bool>,
}

impl<'a> Resolve<'a> for LabelEnv<'a, '_> {
    fn resolve(&self, field: Ref) -> Value<'a> {
        let cx = self.cx;
        let Ref::Entity(field) = field else {
            return Value::Unknown;
        };
        let module = self.module.map(|module| cx.text(module));
        let owned = |text: &str| Value::Text(Cow::Owned(text.to_string()));
        match field {
            EntityField::Module | EntityField::Subject => {
                module.map_or(Value::None, Value::text_or_none)
            }
            EntityField::Symbol => self.symbol.map_or(Value::None, |symbol| {
                if symbol.is_empty() {
                    Value::None
                } else {
                    owned(symbol)
                }
            }),
            EntityField::Path => cx.path_at(self.at).map_or(Value::None, Value::text_or_none),
            EntityField::Name => match self.symbol.filter(|symbol| !symbol.is_empty()).or(module) {
                Some(target) if !target.is_empty() => owned(last_part(target)),
                _ => Value::None,
            },
            EntityField::Decl => match self.symbol {
                Some(symbol) => Value::text_or_none(SymbolFacts::decl(cx.link, symbol)),
                None => Value::None,
            },
            EntityField::Kind => match self.symbol {
                Some(symbol) if !symbol.is_empty() => cx.kind(symbol, true),
                _ => Value::None,
            },
            EntityField::Registry => cx.registry(self.at, false),
            EntityField::Lifecycle => cx.registry(self.at, true),
            EntityField::HandoutZones => cx.handout_zones(self.module),
            EntityField::Door => cx.door(self.module, self.at),
            EntityField::Field(field) => self.label_only(field),
            EntityField::Unknown => Value::Unknown,
        }
    }
}

impl<'a> LabelEnv<'a, '_> {
    /// A field as its labels say, without the domain.
    fn label_only(&self, field: usize) -> Value<'a> {
        let cx = self.cx;
        let rules = cx.rules;
        if rules.labels.fields[field].on_symbol {
            return match self.symbol.filter(|symbol| !symbol.is_empty()) {
                Some(symbol) => rules.symbol_label(cx, symbol, field).unwrap_or(Value::None),
                None => Value::None,
            };
        }
        let Some(at) = self.at else {
            return match cx.namespace_label(self.module, None, field) {
                Some(label) => cx.cell(label),
                None => Value::None,
            };
        };
        let labels = &rules.labels;
        if labels.fields[field].provided && labels.provider_conflicts[at as usize] {
            self.read_conflict.set(true);
        }
        match &labels.labels[field][at as usize] {
            Some(label) => cx.cell(label),
            None => Value::None,
        }
    }
}

/// What an entity selector reads: builtins of the entity, and declared fields with their
/// domain.
pub(crate) struct EntityEnv<'a, 's> {
    pub(crate) cx: Cx<'a>,
    pub module: Option<Sid>,
    pub at: Option<u32>,
    pub symbol: Option<&'s str>,
    /// What a bare `subject` reads, when an entity rule names one (`EntityRule.resolver`).
    pub subject: Option<&'s str>,
}

impl<'a, 's> EntityEnv<'a, 's> {
    /// The environment of a symbol (or of a module, with no symbol) owned by graph module
    /// `owner`, its name and place, when it has one.
    pub(crate) fn of(
        cx: Cx<'a>,
        owner: Option<(Sid, u32)>,
        symbol: Option<&'s str>,
        subject: Option<&'s str>,
    ) -> EntityEnv<'a, 's> {
        EntityEnv {
            cx,
            module: owner.map(|(module, _)| module),
            at: owner.map(|(_, at)| at),
            symbol,
            subject,
        }
    }
}

impl<'a> Resolve<'a> for EntityEnv<'a, '_> {
    fn resolve(&self, field: Ref) -> Value<'a> {
        let Ref::Entity(field) = field else {
            return Value::Unknown;
        };
        let label = LabelEnv {
            cx: self.cx,
            module: self.module,
            at: self.at,
            symbol: self.symbol,
            read_conflict: Flag::new(false),
        };
        match field {
            EntityField::Subject if self.subject.is_some() => {
                Value::Text(Cow::Owned(self.subject.unwrap_or_default().to_string()))
            }
            EntityField::Field(at) => {
                let symbol = self.symbol.filter(|symbol| !symbol.is_empty());
                self.cx.field_value(at, self.module, self.at, symbol)
            }
            other => label.resolve(Ref::Entity(other)),
        }
    }
}

/// The interned value of attr `name` of edge `id`, if it has one.
pub fn attr_sid(link: &Link, id: u32, name: Option<Sid>) -> Option<Sid> {
    let name = name?;
    link.edges
        .attrs_with(id)
        .find(|(key, _)| *key == name)
        .map(|(_, value)| *value)
}
