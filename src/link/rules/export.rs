//! The export primitive: does an export hand out a denied shape? Every member of an export is
//! checked, recursively through the types its signatures, fields and bases name. The rule's
//! Python class (hoglint/rules/exports.py `ExportPrimitive`) writes the plan and words the rows.

use super::Rules;
use super::env::{Cx, EntityEnv, Env, Role, attr_sid};
use super::plan::{ExportRulePlan, ShapePlan};
use super::selector::{Compiler, EntityField, Node, Ref, evaluate};
use super::signature::{callable_of, is_private};
use super::symbols::SymbolFacts;
use super::value::{Truth, Value, render};
use crate::link::Link;
use crate::link::answer::bindings::Binding;
use crate::link::intern::{EMPTY, Sid};
use crate::link::scope::Res;
use crate::link::surface::HandOut;
use rustc_hash::{FxHashMap, FxHashSet};
use std::rc::Rc;

/// A `[shapes]` policy (`ShapePolicy`).
pub struct Shape {
    data: Vec<String>,
    allow: Vec<String>,
    deny: Vec<String>,
    /// `behavior`: the shape that makes a behavior class where `owned_elsewhere` holds for a class
    /// of it in the lineage.
    behavior: Option<String>,
    /// `unknown = "incomplete"`.
    incomplete: bool,
    /// `signatures = true`: an allowed class's methods are part of the contract too.
    signatures: bool,
    /// `allow_symbols`: a symbol it holds for is allowed as it stands.
    allow_symbols: Option<Node>,
    /// `owned_elsewhere`: a class it holds for is its owner's contract, so an allowed class that
    /// is no data shape is walked only where it does not hold.
    owned_elsewhere: Option<Node>,
    /// `unknown_types`: the types a slot's row reads as unknown under this policy.
    unknown_types: Vec<String>,
}

impl Shape {
    pub fn new(plan: &ShapePlan, entity: &Compiler) -> Result<Shape, String> {
        Ok(Shape {
            data: plan.data.clone(),
            allow: plan.allow.clone(),
            deny: plan.deny.clone(),
            behavior: plan.behavior.clone(),
            incomplete: plan.incomplete,
            signatures: plan.signatures,
            allow_symbols: entity.optional(&plan.allow_symbols)?,
            owned_elsewhere: entity.optional(&plan.owned_elsewhere)?,
            unknown_types: plan.unknown_types.clone(),
        })
    }

    /// The entity selectors the policy reads: `allow_symbols` and `owned_elsewhere`.
    pub fn reads(&self) -> Vec<&Node> {
        self.allow_symbols
            .iter()
            .chain(&self.owned_elsewhere)
            .collect()
    }
}

/// One identity column of an export finding: what a ref of the rule's `identity` reads.
#[derive(Clone, Copy)]
enum Column {
    /// `edge.label`: the finding's label.
    Label,
    /// `edge.kind`: "export".
    Kind,
    /// Any other `edge.*`: none.
    NoEdge,
    /// `dst.symbol`: the symbol checked.
    Symbol,
    /// `dst.<name>`: the symbol, read as an entity.
    Dst(EntityField),
    /// `src.module`, `src.symbol`, `src.subject`: the exporting module.
    Module,
    /// Any other `src.<name>`: the exporting module, read as an entity.
    Src(EntityField),
}

/// A signature rule of `slots_reported_by`: where it reads rows (the parts of its
/// selection that read only the source; None for every module), which slots it judges (the other
/// parts; None for every slot), the endpoint it reads a row's destination by, and the contexts it
/// reads and leaves out.
pub struct SlotRule {
    pub scope: Option<Node>,
    pub rest: Option<Node>,
    pub role: Role,
    pub include: u8,
    pub exclude: u8,
}

impl SlotRule {
    /// Whether the rule's contexts take edge `id`'s (`context_ok`).
    fn reads(&self, link: &Link, id: u32) -> bool {
        link.edges.context_ok(id, self.include, self.exclude)
    }
}

/// What an export rule adds to a rule.
pub struct ExportRule {
    exports: Vec<usize>,
    /// Its `from`: the export modules it judges, read of the module alone.
    pub start: Option<Node>,
    /// `slots_reported_by`: the named signature rules; a slot whose row one of them reads is judged by
    /// its class's shape only. Empty when the rule judges every slot in full.
    slot_rules: Vec<SlotRule>,
    include: u8,
    exclude: u8,
    on_unknown: String,
    on_unresolved: String,
    columns: Vec<Column>,
}

impl ExportRule {
    pub fn new(
        plan: &ExportRulePlan,
        identity: &[Vec<String>],
        entity: &Compiler,
        start: Option<Node>,
        slot_rules: Vec<SlotRule>,
    ) -> ExportRule {
        let field = |name: &str| match entity.reference(&[name.to_string()]) {
            Ref::Entity(found) => found,
            _ => EntityField::Unknown,
        };
        let columns = identity
            .iter()
            .map(|path| {
                let name = path.last().map_or("", String::as_str);
                let root = if path.len() == 2 {
                    path[0].as_str()
                } else {
                    ""
                };
                match (root, name) {
                    ("edge", "label") => Column::Label,
                    ("edge", "kind") => Column::Kind,
                    ("edge", _) => Column::NoEdge,
                    ("dst", "symbol") => Column::Symbol,
                    ("dst", _) => Column::Dst(field(name)),
                    (_, "module" | "symbol" | "subject") => Column::Module,
                    _ => Column::Src(field(name)),
                }
            })
            .collect();
        ExportRule {
            exports: plan.exports.clone(),
            start,
            slot_rules,
            include: plan.include,
            exclude: plan.exclude,
            on_unknown: plan.on_unknown.clone(),
            on_unresolved: plan.on_unresolved.clone(),
            columns,
        }
    }

    /// The selectors it compiles: its `from`, then the named rules' source parts and slot
    /// policies.
    pub fn nodes(&self) -> Vec<&Node> {
        let scopes = self
            .slot_rules
            .iter()
            .filter_map(|rule| rule.scope.as_ref());
        let rests = self.slot_rules.iter().filter_map(|rule| rule.rest.as_ref());
        self.start.iter().chain(scopes).chain(rests).collect()
    }

    /// The fields its identity columns read of a module or a symbol.
    pub fn refs(&self, out: &mut Vec<Ref>) {
        for column in &self.columns {
            if let Column::Src(field) | Column::Dst(field) = column {
                out.push(Ref::Entity(*field));
            }
        }
    }
}

/// What an export rule reports, in order, as data: the rule's Python class words every message
/// and reason.
#[derive(PartialEq, Eq)]
pub enum ExportRow {
    Finding {
        symbol: String,
        module: String,
        label: String,
        trail: Vec<String>,
        edge: Option<u32>,
        ledgerable: bool,
        unknown: bool,
        identity: Vec<String>,
        /// The module the symbol belongs to, or the symbol.
        subject: String,
    },
    /// A symbol the rule cannot tell about, reported as incomplete: why, by its code
    /// (`exports.UNKNOWN_WHY`), and the export's name or the slot the reason names.
    Unknown {
        symbol: String,
        module: String,
        trail: Vec<String>,
        why: &'static str,
        detail: String,
    },
    /// An import that did not resolve, reported as incomplete.
    Unresolved { surface: String, module: String },
}

/// The module-scope `kind` edges of a module: the imports that can bind a name it hands out.
pub(crate) fn module_scope_imports(link: &Link, kind: Sid, module: Sid) -> Vec<Binding> {
    let binds = link.core.it.get("binds");
    let edges = &link.edges;
    let mut result = Vec::new();
    if !link.hand_outs.contains_key(&module) {
        return result;
    }
    let keyed = link.bindings.as_ref();
    if let Some(bindings) = keyed
        && let Some(entries) = bindings.get(&(module, kind))
    {
        result.clone_from(entries);
        for b in &mut result {
            if !link.pending_rows.is_empty() && edges.candidates.is_none() {
                b.witness |= crate::link::answer::bindings::TAG;
            }
            if let Some(extra) = edges.refined.get(&b.witness) {
                b.names.extend(
                    extra
                        .attrs
                        .iter()
                        .filter_map(|&(k, v)| (Some(k) == binds).then_some(v)),
                );
            }
        }
    }
    for &id in link.ids_from(kind, module) {
        if keyed.is_some() && edges.local_pack(id).is_none() {
            continue;
        }
        let scope = link.site_of(id).1;
        if scope != link.settings.module_scope && scope != EMPTY {
            continue;
        }
        result.push(Binding {
            witness: id,
            site: (link.file_key(id), link.line_col(id).0, link.line_col(id).1),
            pack: (id as usize >= edges.core_len()).then(|| {
                edges
                    .pack_index(&link.core.it)
                    .address(id - edges.core_len() as u32)
            }),
            kind,
            res: edges.res_of(id),
            context: edges.seen_ctx(id),
            surface: edges.surface_of(id),
            targets: edges.targets_of(id).to_vec(),
            names: edges
                .attrs_with(id)
                .filter_map(|&(k, v)| (Some(k) == binds).then_some(v))
                .collect(),
        });
    }
    result
}

pub(crate) fn binds_handed(found: &HandOut, binding: &Binding) -> bool {
    binding.names.iter().any(|name| found.handed.contains(name))
}

/// The link's edges an export rule reads, gathered while the link can still build its indexes.
#[derive(serde::Serialize, serde::Deserialize, PartialEq, Eq)]
pub(crate) struct ExportInputs {
    /// (module, path) of every graph module an export covers, per export, in module name order.
    covered: Vec<Vec<(Sid, u32)>>,
    /// Module-scope import edges, then `rebind` edges, per covered module.
    imports: FxHashMap<Sid, Vec<Binding>>,
    /// (callable, edge) of every `exposes` edge, per module.
    exposes: FxHashMap<Sid, Vec<(Sid, u32)>>,
}

impl ExportInputs {
    /// (module, place) of every graph module an export covers, per export.
    pub(crate) fn covered(&self) -> &[Vec<(Sid, u32)>] {
        &self.covered
    }

    /// A covered module's module-scope import edges, then its `rebind` edges.
    pub(crate) fn imports_of(&self, module: Sid) -> &[Binding] {
        self.imports.get(&module).map_or(&[][..], Vec::as_slice)
    }

    pub(crate) fn read(rules: &Rules, link: &Link) -> ExportInputs {
        let it = &link.core.it;
        // An uncovered module contributes to no export batch.
        let mut order: Vec<u32> = rules
            .labels
            .exports_of
            .iter()
            .enumerate()
            .filter(|(_, bits)| **bits != 0)
            .map(|(at, _)| at as u32)
            .collect();
        order.sort_by(|a, b| {
            it.s(rules.modules[*a as usize])
                .cmp(it.s(rules.modules[*b as usize]))
        });
        let mut covered = vec![Vec::new(); rules.exports.len()];
        for &at in &order {
            let bits = rules.labels.exports_of[at as usize];
            for (export, found) in covered.iter_mut().enumerate() {
                if bits & (1 << export) != 0 {
                    found.push((rules.modules[at as usize], at));
                }
            }
        }
        let mut imports: FxHashMap<Sid, Vec<Binding>> = FxHashMap::default();
        let kinds: Vec<Sid> = ["import", "rebind"]
            .iter()
            .filter_map(|kind| link.kind_sid(kind))
            .collect();
        for module in covered.iter().flatten().map(|(module, _)| *module) {
            if imports.contains_key(&module) {
                continue;
            }
            let ids = kinds
                .iter()
                .flat_map(|&kind| module_scope_imports(link, kind, module))
                .collect();
            imports.insert(module, ids);
        }
        let mut exposes = FxHashMap::default();
        if let Some(kind) = link.kind_sid("exposes") {
            let callable = link.core.it.get("callable");
            for &module in link.source_modules(kind) {
                let ids = link.ids_from(kind, module);
                let named = ids
                    .iter()
                    .copied()
                    .map(|id| (callable_of(link, id, callable), id))
                    .collect();
                exposes.insert(module, named);
            }
        }
        ExportInputs {
            covered,
            imports,
            exposes,
        }
    }
}

/// How a member's slot reached a symbol, left to a named rule or judged here. An
/// exported symbol is reached by none.
#[derive(Clone, Copy, Hash, Eq, PartialEq)]
struct SlotRead {
    left: bool,
    /// A field of a class owned elsewhere (`owned_elsewhere`), read while that class is walked:
    /// only a denied kind is reported, and the walk goes on into a class the product owns.
    core: bool,
}

/// A graph module as `Cx::module_of_symbol` gives it: its name and its place.
type Place = (Sid, u32);

/// The attr names the walk reads of a row, interned once.
#[derive(Clone, Copy)]
struct Keys {
    callable: Option<Sid>,
    slot: Option<Sid>,
    alias: Option<Sid>,
    annotation: Option<Sid>,
}

/// Shape names of a symbol, and whether the facts were enough to be sure.
type Shapes = (FxHashSet<String>, bool);

/// (module, public name) of each hand-out of a symbol by the files of one export and root.
type Handing = FxHashMap<String, Vec<(Place, String)>>;

/// One run of an export rule.
pub(crate) struct Walk<'a> {
    cx: Cx<'a>,
    rule: &'a ExportRule,
    inputs: &'a ExportInputs,
    rows: Vec<ExportRow>,
    reported: FxHashSet<(String, String, String)>,
    visited: FxHashSet<(String, usize, String)>,
    /// The types walked on through a field of a class core defines (`check_core`).
    core_visited: FxHashSet<(String, usize, String)>,
    shapes: FxHashMap<String, Shapes>,
    /// `allow_symbols` and the walk per (shape, symbol): many export modules name one type.
    allowed: FxHashMap<(usize, String), bool>,
    walked: FxHashMap<(usize, String), bool>,
    exposes_by_name: FxHashMap<Sid, FxHashMap<String, Vec<u32>>>,
    top_level: FxHashMap<Sid, Vec<String>>,
    /// The named rules whose source part holds for a module.
    holding: FxHashMap<Sid, Vec<usize>>,
    keys: Keys,
    /// (module, public name) of every hand-out of a symbol by the files of the export and root of
    /// the module in hand.
    handing: Rc<Handing>,
    /// The answers of `slot_policy_leaves_out`, per row.
    slot_policy_answers: FxHashMap<u32, bool>,
    /// Per module, its exposes rows by their exact callable.
    copy_index: FxHashMap<Sid, FxHashMap<Sid, Vec<u32>>>,
}

impl<'a> Walk<'a> {
    pub(crate) fn new(cx: Cx<'a>, rule: &'a ExportRule, inputs: &'a ExportInputs) -> Walk<'a> {
        Walk {
            cx,
            rule,
            inputs,
            rows: Vec::new(),
            reported: FxHashSet::default(),
            visited: FxHashSet::default(),
            core_visited: FxHashSet::default(),
            shapes: FxHashMap::default(),
            allowed: FxHashMap::default(),
            walked: FxHashMap::default(),
            exposes_by_name: FxHashMap::default(),
            top_level: FxHashMap::default(),
            holding: FxHashMap::default(),
            keys: Keys {
                callable: cx.it().get("callable"),
                slot: cx.it().get("slot"),
                alias: cx.it().get("alias"),
                annotation: cx.it().get("annotation"),
            },
            handing: Rc::default(),
            slot_policy_answers: FxHashMap::default(),
            copy_index: FxHashMap::default(),
        }
    }

    pub(crate) fn run(mut self) -> Vec<ExportRow> {
        self.visit();
        self.rows
    }

    fn visit(&mut self) {
        let rules = self.cx.rules;
        for &export in &self.rule.exports {
            let shape = rules.export_shapes[export];
            let handed_by_root = self.hand_out_index(export);
            for &(module, at) in &self.inputs.covered[export] {
                if !self.judges(module) {
                    continue;
                }
                let root = self.covered_root(export, at);
                self.handing = handed_by_root.get(&root).cloned().unwrap_or_default();
                let module_name = self.cx.text(module).to_string();
                self.one(export, module, at, shape, &module_name);
            }
        }
    }

    fn one(&mut self, export: usize, module: Sid, at: u32, shape: usize, module_name: &str) {
        let rules = self.cx.rules;
        let exported = self.exported_symbols(module);
        for (symbol, edge) in exported {
            let member = rules.export_member(self.cx.link, &rules.exports[export], Some(&symbol));
            match member {
                Truth::False => {}
                Truth::Unknown => {
                    let trail = vec![symbol.clone()];
                    let name = &rules.export_names[export];
                    let why = ("not-member", name.as_str());
                    self.unknown(&symbol, module_name, shape, &trail, edge, why);
                }
                Truth::True => {
                    let trail = vec![symbol.clone()];
                    if edge.is_some() && self.is_unknown_value(module, &symbol) {
                        self.unknown(&symbol, module_name, shape, &trail, edge, ("value", ""));
                        continue;
                    }
                    self.check(&symbol, module_name, shape, edge, &trail, None);
                }
            }
        }
        for symbol in self.listed_unknown(module) {
            let member = rules.export_member(self.cx.link, &rules.exports[export], Some(&symbol));
            let code = match member {
                Truth::False => continue,
                Truth::Unknown => "not-member",
                Truth::True => "listed",
            };
            let trail = vec![symbol.clone()];
            let why = (code, rules.export_names[export].as_str());
            self.unknown(&symbol, module_name, shape, &trail, None, why);
        }
        self.check_alias_rows(export, (module, at), module_name, shape);
    }

    /// Whether a handed-out name resolves to an assignment of no literal constant
    /// (`HandOut.unknown_values`).
    fn is_unknown_value(&self, module: Sid, symbol: &str) -> bool {
        let link = self.cx.link;
        let Some(found) = link.hand_outs.get(&module) else {
            return false;
        };
        link.core
            .it
            .get(symbol)
            .is_some_and(|sid| found.unknown_values.contains(&sid))
    }

    /// The names `__all__` lists that the module binds by nothing the engine can tell, as symbols,
    /// sorted.
    fn listed_unknown(&self, module: Sid) -> Vec<String> {
        let link = self.cx.link;
        let Some(found) = link.hand_outs.get(&module) else {
            return Vec::new();
        };
        let name = self.cx.text(module);
        let mut out: Vec<String> = found
            .unknown
            .iter()
            .map(|&unknown| format!("{name}.{}", link.core.it.s(unknown)))
            .collect();
        out.sort();
        out
    }

    /// Whether the rule judges what a module exports, by its `from` read of the module alone. A
    /// module it cannot tell about is judged.
    fn judges(&self, module: Sid) -> bool {
        let Some(start) = &self.rule.start else {
            return true;
        };
        evaluate(start, &self.cx.module_env(module)) != Truth::False
    }

    /// The names of `graph.symbols`, sorted once for every export rule, at the first walk that
    /// asks: an offer reads imports alone. A restored link finds the names core declares by their
    /// file, so there these are only the ones packs wrote.
    fn sorted_symbols(&self) -> &'a [String] {
        let link = self.cx.link;
        self.cx.rules.export_symbols.get_or_init(|| {
            let ids = if link.membership.is_some() {
                link.symbols.added.keys().copied().collect()
            } else {
                SymbolFacts::all_symbols(link)
            };
            let mut names: Vec<_> = ids
                .into_iter()
                .map(|id| link.core.it.s(id).to_owned())
                .collect();
            names.sort_unstable();
            names
        })
    }

    /// The module's public top-level symbols, sorted.
    fn top_level(&mut self, module: Sid) -> Vec<String> {
        if let Some(found) = self.top_level.get(&module) {
            return found.clone();
        }
        let name = self.cx.text(module);
        let prefix = format!("{name}.");
        let link = self.cx.link;
        let sorted = self.sorted_symbols();
        let scoped;
        let symbols = if link.membership.is_some() {
            // A nested name in a parent module can have this exact
            // prefix. Include those declarations and pack additions.
            let mut names = Vec::new();
            let mut owner = Some(name);
            while let Some(text) = owner {
                if let Some(files) = link
                    .core
                    .it
                    .get(text)
                    .and_then(|id| link.symbol_owners.get(&id))
                {
                    for file in files {
                        for &at in link.symbols.by_file.get(file).into_iter().flatten() {
                            let full = link.core.it.s(link.symbols.order[at].0);
                            if full.starts_with(&prefix) {
                                names.push(full.to_owned());
                            }
                        }
                    }
                }
                owner = text.rsplit_once('.').map(|(m, _)| m);
            }
            let start = sorted.partition_point(|symbol| symbol.as_str() < prefix.as_str());
            names.extend(
                sorted[start..]
                    .iter()
                    .take_while(|symbol| symbol.starts_with(&prefix))
                    .cloned(),
            );
            names.sort_unstable();
            names.dedup();
            scoped = names;
            &scoped
        } else {
            sorted
        };
        let start = symbols.partition_point(|symbol| symbol.as_str() < prefix.as_str());
        let mut found = Vec::new();
        for symbol in &symbols[start..] {
            let Some(rest) = symbol.strip_prefix(&prefix) else {
                break;
            };
            if rest.is_empty() || rest.contains('.') || rest.starts_with('_') {
                continue;
            }
            if self.cx.module_of_symbol(symbol).map(|(found, _)| found) == Some(module) {
                found.push(symbol.clone());
            }
        }
        self.top_level.insert(module, found.clone());
        found
    }

    /// Whether a module hands out what an import edge binds (`Graph.hand_outs`).
    fn hands_out(&self, module: Sid, binding: &Binding) -> bool {
        let link = self.cx.link;
        let Some(found) = link.hand_outs.get(&module) else {
            return false;
        };
        found.unread || binds_handed(found, binding)
    }

    /// The directory an export's `within` names for the covered module at place `at`.
    fn covered_root(&self, export: usize, at: u32) -> String {
        let rules = self.cx.rules;
        let path = rules.module_path(self.cx.link, at);
        rules.exports[export].covered_root(path).unwrap_or_default()
    }

    /// Per captured root of an export, (module, name) of every public name a file of that root
    /// binds a handed-out import's symbol to, in module order. Every file counts, also one the rule
    /// does not judge.
    fn hand_out_index(&self, export: usize) -> FxHashMap<String, Rc<Handing>> {
        let mut out: FxHashMap<String, Handing> = FxHashMap::default();
        for &(module, at) in &self.inputs.covered[export] {
            let by_symbol = out.entry(self.covered_root(export, at)).or_default();
            let imports = self
                .inputs
                .imports
                .get(&module)
                .map_or(&[][..], Vec::as_slice);
            for binding in imports {
                if !self.hands_out(module, binding) {
                    continue;
                }
                let name = binding.names.first().map_or("", |&n| self.cx.text(n));
                if name.is_empty()
                    || is_private(name)
                    || !binding.allows(self.rule.include, self.rule.exclude)
                {
                    continue;
                }
                if binding.res == Res::Unresolved {
                    continue;
                }
                for target in &binding.targets {
                    if target.s == EMPTY {
                        continue;
                    }
                    let symbol = format!("{}.{}", self.cx.text(target.m), self.cx.text(target.s));
                    let places = by_symbol.entry(symbol).or_default();
                    let place = ((module, at), name.to_string());
                    if !places.contains(&place) {
                        places.push(place);
                    }
                }
            }
        }
        out.into_iter()
            .map(|(root, handing)| (root, Rc::new(handing)))
            .collect()
    }

    /// Whether a module hands out `*`: a star import whose names cannot be read.
    fn hands_out_star(&self, module: Sid) -> bool {
        let link = self.cx.link;
        link.hand_outs
            .get(&module)
            .is_some_and(|found| found.handed.contains(&link.core.star()))
    }

    /// The top-level symbols and the private ones `__all__` lists, then the imports the module
    /// hands out; an import that did not resolve is reported on the way, and so is a star import
    /// whose names cannot be read.
    fn exported_symbols(&mut self, module: Sid) -> Vec<(String, Option<u32>)> {
        let mut out: Vec<(String, Option<u32>)> = self
            .top_level(module)
            .into_iter()
            .map(|symbol| (symbol, None))
            .collect();
        let module_name = self.cx.text(module).to_string();
        if let Some(found) = self.cx.link.hand_outs.get(&module) {
            let it = &self.cx.it();
            let mut private: Vec<String> = found
                .listed_private
                .iter()
                .map(|&name| format!("{module_name}.{}", it.s(name)))
                .collect();
            private.sort();
            out.extend(private.into_iter().map(|symbol| (symbol, None)));
        }
        let imports = self
            .inputs
            .imports
            .get(&module)
            .cloned()
            .unwrap_or_default();
        for binding in imports {
            if !binding.allows(self.rule.include, self.rule.exclude)
                || !self.hands_out(module, &binding)
            {
                continue;
            }
            let id = binding.witness;
            if binding.names.contains(&self.cx.link.core.star()) && binding.res != Res::Unresolved {
                if self.hands_out_star(module) {
                    self.unresolved_import(&binding, &module_name);
                }
                continue;
            }
            let targets = &binding.targets;
            if binding.res == Res::Unresolved || targets.is_empty() {
                self.unresolved_import(&binding, &module_name);
                continue;
            }
            for target in targets {
                if target.s != EMPTY {
                    out.push((
                        format!("{}.{}", self.cx.text(target.m), self.cx.text(target.s)),
                        Some(id),
                    ));
                }
            }
        }
        out
    }

    fn recognize(&mut self, symbol: &str) -> Shapes {
        if let Some(found) = self.shapes.get(symbol) {
            return found.clone();
        }
        let found = self.find_shapes(symbol);
        self.shapes.insert(symbol.to_string(), found.clone());
        found
    }

    /// The shape names of a symbol: its kind, what it declares, dataclass and frozen-dataclass,
    /// and the core shapes its lineage or metaclass gives; and whether the facts were enough to
    /// be sure.
    fn find_shapes(&self, symbol: &str) -> Shapes {
        let cx = self.cx;
        let rules = cx.rules;
        let link = cx.link;
        let mut names: FxHashSet<String> = FxHashSet::default();
        let has = SymbolFacts::has(link, symbol);
        let kind = cx.kind(symbol, has);
        let kind_unknown = kind.is_unknown();
        if let Value::Text(text) = &kind {
            names.insert(text.to_string());
        }
        if !has {
            return (names, !kind_unknown);
        }
        let (ancestors, complete) = rules.facts.ancestors(link, symbol);
        let in_lineage = |bases: &FxHashSet<String>| {
            bases.contains(symbol) || ancestors.iter().any(|name| bases.contains(*name))
        };
        let core = &rules.core_bases;
        match SymbolFacts::decl(link, symbol) {
            "function" => {
                names.insert("function".into());
            }
            "assignment" => {
                names.insert("constant".into());
            }
            "class" => {
                names.insert("class".into());
            }
            _ => {}
        }
        if rules.facts.is_dataclass(link, symbol) {
            names.insert("dataclass".into());
            if rules.facts.is_frozen(link, symbol) {
                names.insert("frozen-dataclass".into());
            }
        }
        for (name, bases) in &core.shapes {
            if in_lineage(bases) {
                names.insert(name.clone());
            }
        }
        let metaclass = SymbolFacts::fact(link, symbol, "metaclass");
        if core.abc_metas.iter().any(|meta| meta == metaclass) {
            names.insert("abc".into());
        }
        (names, complete && !kind_unknown)
    }

    /// A `[shapes]` entity selector, read of a symbol in the module that defines it.
    fn symbol_truth(&self, node: &Node, symbol: &str) -> Truth {
        let owner = self.cx.module_of_symbol(symbol);
        evaluate(node, &EntityEnv::of(self.cx, owner, Some(symbol), None))
    }

    /// Whether what an allowed class's members name is judged: always the fields of a data shape
    /// and of a class with a base of `dataclass_bases`, whoever defines it. Where `owned_elsewhere`
    /// cannot be told, the class is walked.
    fn walks(&mut self, symbol: &str, shapes: &FxHashSet<String>, shape: usize) -> bool {
        let policy = &self.cx.rules.shapes[shape];
        let dataclass_like = shapes.contains("dataclass") || shapes.contains("frozen-dataclass");
        if dataclass_like && policy.data.iter().any(|name| shapes.contains(name)) {
            return true;
        }
        let link = self.cx.link;
        let (ancestors, _) = self.cx.rules.facts.ancestors(link, symbol);
        let bases = &link.settings.dataclass_bases;
        if bases
            .iter()
            .any(|&base| ancestors.contains(self.cx.text(base)))
        {
            return true;
        }
        if !(policy.signatures || dataclass_like) {
            return false;
        }
        self.walk_holds(symbol, shape)
    }

    /// Whether a class is walked: `owned_elsewhere` does not hold for it, or cannot be told.
    fn walk_holds(&mut self, symbol: &str, shape: usize) -> bool {
        let Some(node) = &self.cx.rules.shapes[shape].owned_elsewhere else {
            return true;
        };
        let key = (shape, symbol.to_string());
        if let Some(&found) = self.walked.get(&key) {
            return found;
        }
        let found = self.symbol_truth(node, symbol) != Truth::True;
        self.walked.insert(key, found);
        found
    }

    /// Whether a row is a field of a dataclass-like class's generated `__init__`, or the marker of
    /// a base whose fields are unknown.
    fn constructor_slot(&self, id: u32) -> bool {
        let slot = self.cx.attr(id, self.keys.slot);
        slot.starts_with("field:") || slot == "fields"
    }

    /// Whether the policy's `allow_symbols` holds for a symbol.
    fn allowed_as_is(&mut self, symbol: &str, shape: usize) -> bool {
        let rules = self.cx.rules;
        let Some(node) = &rules.shapes[shape].allow_symbols else {
            return false;
        };
        let key = (shape, symbol.to_string());
        if let Some(&found) = self.allowed.get(&key) {
            return found;
        }
        let found = self.symbol_truth(node, symbol) == Truth::True;
        self.allowed.insert(key, found);
        found
    }

    /// Whether a class is an allowed behavior class: a class of the policy's `behavior` shape in
    /// its lineage, itself included, is owned elsewhere. The config requires `owned_elsewhere`
    /// with `behavior`.
    fn behavior_ok(&mut self, symbol: &str, shape: usize) -> bool {
        let rules = self.cx.rules;
        let policy = &rules.shapes[shape];
        let (Some(kind), Some(owned)) = (&policy.behavior, &policy.owned_elsewhere) else {
            return false;
        };
        let (ancestors, _) = rules.facts.ancestors(self.cx.link, symbol);
        let mut lineage: Vec<String> = ancestors.into_iter().map(str::to_string).collect();
        lineage.push(symbol.to_string());
        lineage.sort();
        lineage.dedup();
        for candidate in lineage {
            let (shapes, _) = self.recognize(&candidate);
            if shapes.contains(kind) && self.symbol_truth(owned, &candidate) == Truth::True {
                return true;
            }
        }
        false
    }

    /// Checks an exported symbol, or one a slot names, and what it names in turn. A check that may
    /// report less than a check of a slot judged here (a slot left to a named rule, or a hand-out
    /// with no slot) marks only a class or a function, whose walk a full check would repeat: a
    /// later full check may still report anything else. Nor does an unknown type in a slot judged
    /// here (`edge` is its row) that every named rule's policy leaves out mark it.
    fn check(
        &mut self,
        symbol: &str,
        module: &str,
        shape: usize,
        edge: Option<u32>,
        trail: &[String],
        slot: Option<SlotRead>,
    ) {
        self.classify(symbol, module, shape, edge, trail, slot);
    }

    fn classify(
        &mut self,
        symbol: &str,
        module: &str,
        shape: usize,
        edge: Option<u32>,
        trail: &[String],
        slot: Option<SlotRead>,
    ) {
        let visit = (module.to_string(), shape, symbol.to_string());
        if self.visited.contains(&visit) {
            return;
        }
        let rules = self.cx.rules;
        let policy = &rules.shapes[shape];
        if self.allowed_as_is(symbol, shape) {
            self.visited.insert(visit);
            return;
        }
        let (shapes, complete) = self.recognize(symbol);
        let mut denied: Vec<&String> = policy
            .deny
            .iter()
            .filter(|name| shapes.contains(*name))
            .collect();
        denied.sort();
        let unknown_type = policy.unknown_types.iter().any(|name| name == symbol);
        if slot.is_some_and(|read| read.left) && (!denied.is_empty() || unknown_type) {
            return;
        }
        if slot.is_some_and(|read| read.core)
            && denied.is_empty()
            && !self.judged_in_full(symbol, shape)
        {
            self.check_core(symbol, module, shape, trail);
            return;
        }
        let judged = slot.is_some_and(|read| !read.left);
        if let (true, Some(row)) = (judged, edge)
            && denied.is_empty()
            && unknown_type
            && self.slot_policy_leaves_out(row)
        {
            return;
        }
        if judged || shapes.contains("class") || shapes.contains("function") {
            self.visited.insert(visit);
        }
        if let Some(first) = denied.first() {
            let label = format!("export-denied({first})");
            self.finding(symbol, module, &label, trail, edge, true, false);
            return;
        }
        if unknown_type {
            self.unknown(symbol, module, shape, trail, edge, ("unknown-type", ""));
            return;
        }
        let unexpanded = self.unexpanded_assignment(symbol, &shapes, slot);
        if !SymbolFacts::has(self.cx.link, symbol) {
            if !complete {
                self.unknown(symbol, module, shape, trail, edge, ("no-facts", ""));
            } else if unexpanded {
                self.unknown(symbol, module, shape, trail, edge, ("alias", ""));
            }
            return;
        }
        if shapes.contains("class") {
            let listed = policy
                .data
                .iter()
                .chain(&policy.allow)
                .any(|name| shapes.contains(name));
            let allowed = listed || self.behavior_ok(symbol, shape);
            if !allowed {
                if !complete {
                    self.unknown(symbol, module, shape, trail, edge, ("bases", ""));
                    return;
                }
                self.finding(
                    symbol,
                    module,
                    "export-shape(class)",
                    trail,
                    edge,
                    true,
                    false,
                );
                return;
            }
            if self.walks(symbol, &shapes, shape) {
                if !complete {
                    self.unknown(symbol, module, shape, trail, edge, ("bases", ""));
                }
                self.check_members(symbol, module, shape, trail);
            }
            return;
        }
        if shapes.contains("function") {
            self.check_members(symbol, module, shape, trail);
            return;
        }
        if unexpanded {
            self.unknown(symbol, module, shape, trail, edge, ("alias", ""));
        }
    }

    /// Whether a type a field of a class core defines names is judged in full there: a symbol the
    /// graph defines that the policy walks (`walk_holds`).
    fn judged_in_full(&mut self, symbol: &str, shape: usize) -> bool {
        SymbolFacts::has(self.cx.link, symbol) && self.walk_holds(symbol, shape)
    }

    /// A type a field of a class core defines names that is no denied kind and is not judged in
    /// full: nothing is reported, but an allowed class the policy walks is walked on, so a denied
    /// kind or a class judged in full deeper down is still found. It does not mark the symbol
    /// visited: a slot of the product's own that names it later is judged in full.
    fn check_core(&mut self, symbol: &str, module: &str, shape: usize, trail: &[String]) {
        let visit = (module.to_string(), shape, symbol.to_string());
        if self.visited.contains(&visit) || !self.core_visited.insert(visit) {
            return;
        }
        let rules = self.cx.rules;
        if !SymbolFacts::has(self.cx.link, symbol) {
            return;
        }
        let (shapes, _) = self.recognize(symbol);
        if !shapes.contains("class") {
            return;
        }
        let policy = &rules.shapes[shape];
        let listed = policy
            .data
            .iter()
            .chain(&policy.allow)
            .any(|name| shapes.contains(name));
        if (listed || self.behavior_ok(symbol, shape)) && self.walks(symbol, &shapes, shape) {
            self.check_members(symbol, module, shape, trail);
        }
    }

    /// Whether a slot judged here names an assignment the producer did not expand, at the top of a
    /// module or in a class body.
    fn unexpanded_assignment(
        &self,
        symbol: &str,
        shapes: &FxHashSet<String>,
        slot: Option<SlotRead>,
    ) -> bool {
        let Some(read) = slot else {
            return false;
        };
        if read.left {
            return false;
        }
        if SymbolFacts::has(self.cx.link, symbol) {
            return shapes.contains("constant");
        }
        self.place_of(symbol).is_some()
    }

    /// The graph module a symbol lies in and its qualname there; None for a module itself or a name
    /// no graph module holds.
    fn place_of<'s>(&self, symbol: &'s str) -> Option<(Place, &'s str)> {
        let owner = self.cx.module_of_symbol(symbol)?;
        let owner_name = self.cx.text(owner.0);
        if owner_name == symbol {
            return None;
        }
        Some((owner, &symbol[owner_name.len() + 1..]))
    }

    /// A module's exposes rows whose callable is `qualname` or lies inside it.
    fn exposes_under(&mut self, module: Sid, qualname: &str) -> Vec<u32> {
        if !self.exposes_by_name.contains_key(&module) {
            let mut found: FxHashMap<String, Vec<u32>> = FxHashMap::default();
            for &(callable, id) in self
                .inputs
                .exposes
                .get(&module)
                .map_or(&[][..], Vec::as_slice)
            {
                let parts: Vec<&str> = self.cx.text(callable).split('.').collect();
                for end in 1..=parts.len() {
                    found.entry(parts[..end].join(".")).or_default().push(id);
                }
            }
            self.exposes_by_name.insert(module, found);
        }
        self.exposes_by_name[&module]
            .get(qualname)
            .cloned()
            .unwrap_or_default()
    }

    /// The rows that are judged, each with the module (as a place) and the qualname length of the
    /// class or callable it belongs to, and whether it is a field of a class owned elsewhere, read
    /// while such a class is walked; the marker row of an expanded alias is left out. Of a class
    /// owned elsewhere, the handed-out class or an ancestor, only the constructor fields are read.
    fn member_edges(&mut self, symbol: &str, shape: usize) -> Vec<(u32, Place, usize, bool)> {
        let is_class = SymbolFacts::decl(self.cx.link, symbol) == "class";
        let walked = !is_class || self.walk_holds(symbol, shape);
        let symbol_walked = walked;
        let mut lineage = vec![(symbol.to_string(), walked)];
        if is_class {
            let (ancestors, _) = self.cx.rules.facts.ancestors(self.cx.link, symbol);
            let mut sorted: Vec<String> = ancestors.into_iter().map(str::to_string).collect();
            sorted.sort();
            for ancestor in sorted {
                let walked = self.walk_holds(&ancestor, shape);
                lineage.push((ancestor, walked));
            }
        }
        let mut out = Vec::new();
        for (target, walked) in lineage {
            let Some((owner, qualname)) = self.place_of(&target) else {
                continue;
            };
            for id in self.exposes_under(owner.0, qualname) {
                let read = walked || self.constructor_slot(id);
                if read && self.cx.attr(id, self.keys.alias) != "expanded" {
                    out.push((id, owner, qualname.len(), !symbol_walked && !walked));
                }
            }
        }
        out
    }

    /// A module's exposes rows of a callable's slot.
    fn copies(&mut self, module: Sid, callable_name: &str, slot: Option<Sid>) -> Vec<u32> {
        let link = self.cx.link;
        let keys = self.keys;
        let Some(name) = link.core.it.get(callable_name) else {
            return Vec::new();
        };
        let inputs = self.inputs;
        let by_callable = self.copy_index.entry(module).or_insert_with(|| {
            let mut found: FxHashMap<Sid, Vec<u32>> = FxHashMap::default();
            for &(name, id) in inputs.exposes.get(&module).map_or(&[][..], Vec::as_slice) {
                found.entry(name).or_default().push(id);
            }
            found
        });
        by_callable
            .get(&name)
            .map_or(&[][..], Vec::as_slice)
            .iter()
            .copied()
            .filter(|&id| {
                attr_sid(link, id, keys.callable) == Some(name)
                    && attr_sid(link, id, keys.slot) == slot
            })
            .collect()
    }

    /// (module, name) of each place the producer may hold a copy of the walked symbol's slots,
    /// among the surfaces of the walk's shape policy: each file of the export and root of the
    /// module in hand under each public name it hands the symbol out by, and the module that
    /// defines the symbol under its own name.
    fn copy_places(&self, symbol: &str, shape: usize) -> Vec<(Place, String)> {
        let mut out = self.handing.get(symbol).cloned().unwrap_or_default();
        if let Some((owner, qualname)) = self.place_of(symbol) {
            out.push((owner, qualname.to_string()));
        }
        out.retain(|(place, _)| self.under_policy(place.1, shape));
        out
    }

    /// Whether an export of shape policy `shape` covers the module at place `at`.
    fn under_policy(&self, at: u32, shape: usize) -> bool {
        let rules = self.cx.rules;
        let bits = rules.labels.exports_of[at as usize];
        (0..rules.exports.len())
            .any(|export| bits & (1 << export) != 0 && rules.export_shapes[export] == shape)
    }

    /// Whether a signature rule reads a module's rows for this walk: it holds for the module, which
    /// is a surface of the walk's shape policy.
    fn reads_under(&mut self, module: Place, shape: usize, id: u32) -> bool {
        self.under_policy(module.1, shape) && self.signature_sees(module.0, id)
    }

    /// Whether a slot is left to a signature rule, a public callable's slot whose row that rule
    /// reads.
    fn leaves_slot(
        &mut self,
        id: u32,
        (owner, qualname_len): (Place, usize),
        places: &[(Place, String)],
        shape: usize,
    ) -> bool {
        if self.rule.slot_rules.is_empty() {
            return false;
        }
        let link = self.cx.link;
        let row_callable = self.cx.attr(id, self.keys.callable);
        if !is_private(row_callable) && self.reads_under(owner, shape, id) {
            return true;
        }
        // A row with no `callable` attr is indexed by its site scope: its rest is then empty.
        let rest = row_callable.get(qualname_len..).unwrap_or("");
        let slot = attr_sid(link, id, self.keys.slot);
        for (place, name) in places {
            let copy = format!("{name}{rest}");
            if is_private(&copy) {
                continue;
            }
            for found in self.copies(place.0, &copy, slot) {
                if self.signature_sees(place.0, found) {
                    return true;
                }
            }
        }
        false
    }

    /// The named rules, by place, whose source part holds for a module. A module a rule cannot tell
    /// about is not held.
    fn holding_rules(&mut self, module: Sid) -> &[usize] {
        if !self.holding.contains_key(&module) {
            let env = self.cx.module_env(module);
            let found = (0..self.rule.slot_rules.len())
                .filter(|&at| match &self.rule.slot_rules[at].scope {
                    None => true,
                    Some(node) => evaluate(node, &env) == Truth::True,
                })
                .collect();
            self.holding.insert(module, found);
        }
        &self.holding[&module]
    }

    /// Whether a named rule reads row `id` in a module: its source part holds for the module and
    /// its contexts take the row's.
    fn signature_sees(&mut self, module: Sid, id: u32) -> bool {
        let link = self.cx.link;
        let rule = self.rule;
        self.holding_rules(module)
            .iter()
            .any(|&at| rule.slot_rules[at].reads(link, id))
    }

    /// Whether every named signature rule's slot policy is false for row `id`. Unknown counts as
    /// true.
    fn slot_policy_leaves_out(&mut self, id: u32) -> bool {
        if let Some(&found) = self.slot_policy_answers.get(&id) {
            return found;
        }
        let found = self.find_slot_policy_leaves_out(id);
        self.slot_policy_answers.insert(id, found);
        found
    }

    fn find_slot_policy_leaves_out(&self, id: u32) -> bool {
        if self.rule.slot_rules.is_empty() {
            return false;
        }
        let cx = self.cx;
        let src = cx.src_endpoint(id);
        let mut dsts = Vec::new();
        for policy in &self.rule.slot_rules {
            let Some(rest) = &policy.rest else {
                return false;
            };
            cx.dst_endpoints(id, policy.role, &mut dsts);
            if dsts.is_empty() {
                return false;
            }
            for dst in &dsts {
                if evaluate(rest, &Env::new(cx, Some(id), src, *dst)) != Truth::False {
                    return false;
                }
            }
        }
        true
    }

    /// The types one slot row names, judged in full or, where a signature rule reads the row, by
    /// their shape only. A field of a class core defines reports no missing or unread annotation
    /// and no unresolved name.
    fn judge_row(
        &mut self,
        symbol: &str,
        module: &str,
        shape: usize,
        trail: &[String],
        id: u32,
        read: SlotRead,
    ) {
        let link = self.cx.link;
        let Keys {
            annotation, slot, ..
        } = self.keys;
        let shape_only = read.left || read.core;
        let written = self.cx.attr(id, annotation);
        if written == "missing" || written == "unread" {
            if !shape_only {
                let code = if written == "missing" {
                    "no-annotation"
                } else {
                    "unread-annotation"
                };
                let why = (code, self.cx.attr(id, slot));
                self.unknown(symbol, module, shape, trail, Some(id), why);
            }
            return;
        }
        let edges = &link.edges;
        if edges.res_of(id) == Res::Unresolved {
            if !shape_only {
                self.unresolved(id, module);
            }
            return;
        }
        let targets = edges.targets_of(id);
        let names: Vec<String> = if targets.is_empty() {
            vec![self.cx.text(edges.surface_of(id)).to_string()]
        } else {
            targets
                .iter()
                .map(|target| match target.s {
                    EMPTY => self.cx.text(target.m).to_string(),
                    name => format!("{}.{}", self.cx.text(target.m), self.cx.text(name)),
                })
                .collect()
        };
        for name in names {
            if !name.is_empty() && !trail.contains(&name) {
                let mut deeper = trail.to_vec();
                deeper.push(name.clone());
                self.check(&name, module, shape, Some(id), &deeper, Some(read));
            }
        }
    }

    /// A name a file of the same export and root hands the symbol out by names the copy of a slot.
    fn check_members(&mut self, symbol: &str, module: &str, shape: usize, trail: &[String]) {
        let places = self.copy_places(symbol, shape);
        for (id, owner, qualname_len, core) in self.member_edges(symbol, shape) {
            let left = self.leaves_slot(id, (owner, qualname_len), &places, shape);
            self.judge_row(symbol, module, shape, trail, id, SlotRead { left, core });
        }
    }

    /// The rows of the type aliases (slot `alias`) and the annotated constants (slot `constant`)
    /// a module hands out, each judged as a slot of the name it is handed out by; the marker row
    /// of an alias itself is left out.
    fn check_alias_rows(&mut self, export: usize, place: Place, module: &str, shape: usize) {
        let rules = self.cx.rules;
        let ids: Vec<u32> = self
            .inputs
            .exposes
            .get(&place.0)
            .map(|rows| rows.iter().map(|&(_, id)| id).collect())
            .unwrap_or_default();
        for id in ids {
            let slot = self.cx.attr(id, self.keys.slot);
            if !matches!(slot, "alias" | "constant")
                || self.cx.attr(id, self.keys.alias) == "expanded"
            {
                continue;
            }
            let callable = self.cx.attr(id, self.keys.callable).to_string();
            let symbol = format!("{module}.{callable}");
            let trail = vec![symbol.clone()];
            match rules.export_member(self.cx.link, &rules.exports[export], Some(&symbol)) {
                Truth::False => continue,
                Truth::Unknown => {
                    let why = ("not-member", rules.export_names[export].as_str());
                    self.unknown(&symbol, module, shape, &trail, Some(id), why);
                    continue;
                }
                Truth::True => {}
            }
            let left = self.leaves_slot(id, (place, callable.len()), &[], shape);
            let read = SlotRead { left, core: false };
            self.judge_row(&symbol, module, shape, &trail, id, read);
        }
    }

    /// One identity column, rendered.
    fn column(&self, column: Column, symbol: &str, module: &str, label: &str) -> String {
        let cx = self.cx;
        let entity = |field: EntityField, owner: Option<(Sid, u32)>, symbol: Option<&str>| {
            let env = EntityEnv::of(cx, owner, symbol, None);
            render(&super::selector::Resolve::resolve(&env, Ref::Entity(field)))
        };
        match column {
            Column::Label => label.to_string(),
            Column::Kind => "export".to_string(),
            Column::NoEdge => render(&Value::None),
            Column::Symbol => symbol.to_string(),
            Column::Dst(field) => entity(field, cx.module_of_symbol(symbol), Some(symbol)),
            Column::Module => module.to_string(),
            Column::Src(field) => entity(field, cx.module_named(module), None),
        }
    }

    #[expect(
        clippy::too_many_arguments,
        reason = "one argument per field of the finding row"
    )]
    fn finding(
        &mut self,
        symbol: &str,
        module: &str,
        label: &str,
        trail: &[String],
        edge: Option<u32>,
        ledgerable: bool,
        unknown: bool,
    ) {
        let key = (symbol.to_string(), module.to_string(), label.to_string());
        if !self.reported.insert(key) {
            return;
        }
        let identity = self
            .rule
            .columns
            .iter()
            .map(|column| self.column(*column, symbol, module, label))
            .collect();
        let subject = match self.cx.module_of_symbol(symbol) {
            Some((owner, _)) => self.cx.text(owner).to_string(),
            None => symbol.to_string(),
        };
        self.rows.push(ExportRow::Finding {
            symbol: symbol.to_string(),
            module: module.to_string(),
            label: label.to_string(),
            trail: trail.to_vec(),
            edge,
            ledgerable,
            unknown,
            identity,
            subject,
        });
    }

    /// A symbol the rule cannot tell about: an incomplete item where the shape policy or
    /// `on_unknown` says so, else a finding; `why` is the reason's code and the name it holds.
    fn unknown(
        &mut self,
        symbol: &str,
        module: &str,
        shape: usize,
        trail: &[String],
        edge: Option<u32>,
        why: (&'static str, &str),
    ) {
        let incomplete =
            self.cx.rules.shapes[shape].incomplete || self.rule.on_unknown == "incomplete";
        if incomplete {
            self.rows.push(ExportRow::Unknown {
                symbol: symbol.to_string(),
                module: module.to_string(),
                trail: trail.to_vec(),
                why: why.0,
                detail: why.1.to_string(),
            });
            return;
        }
        let ledgerable = self.rule.on_unknown == "finding";
        self.finding(
            symbol,
            module,
            "export-unknown",
            trail,
            edge,
            ledgerable,
            true,
        );
    }

    fn unresolved_import(&mut self, binding: &Binding, module: &str) {
        let link = self.cx.link;
        let (id, kind, surface) = if let Some(addr) = binding.pack {
            let (id, row) = link
                .edges
                .pack_row(&link.core.it, &addr)
                .expect("current pack witness");
            (id, row.kind, row.surface)
        } else {
            (binding.witness, binding.kind, binding.surface)
        };
        self.unresolved_value(id, module, self.cx.text(kind), self.cx.text(surface));
    }

    fn unresolved(&mut self, id: u32, module: &str) {
        let edges = &self.cx.link.edges;
        self.unresolved_value(
            id,
            module,
            self.cx.text(edges.kind_of(id)),
            self.cx.text(edges.surface_of(id)),
        );
    }

    fn unresolved_value(&mut self, id: u32, module: &str, kind: &str, surface: &str) {
        let surface = surface.to_owned();
        if self.rule.on_unresolved == "incomplete" {
            self.rows.push(ExportRow::Unresolved {
                surface,
                module: module.to_string(),
            });
            return;
        }
        let ledgerable = self.rule.on_unresolved == "finding";
        let label = format!("unresolved-{kind}");
        let trail = vec![surface.clone()];
        self.finding(&surface, module, &label, &trail, Some(id), ledgerable, true);
    }
}
