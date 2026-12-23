//! Rule evaluation over the link (D39, phase N1): labels, kinds and exports of the run, and the
//! judgment of every candidate edge and each of its destinations, with no grouping.
//!
//! Python hands over a plan (`plan.rs`): the config as data. The evaluator reads the graph's
//! modules, symbols and edges from the link, computes every module's labels once, and judges
//! edges in parallel chunks; the output is the same at any thread count. It is the only judge:
//! Python words the rows it gives. The stored runs and tables (`tests/native/generated_runs.jsonl`,
//! `tests/model_repo/`) and `tests/rules/judgment.txt` hold what it gives, row order included.

mod columns;
pub mod conflicts;
pub mod coverage;
pub mod cycle;
mod delta;
pub mod edges;
pub mod entities;
pub mod env;
pub mod explain;
pub mod export;
pub mod focus;
pub mod glob;
mod inputs;
pub mod labels;
pub mod offers;
pub mod pass;
pub mod path_labels;
pub mod plan;
pub mod producers;
pub mod reach;
pub mod selector;
pub mod signature;
pub mod sources;
pub mod staged;
pub mod strings;
pub mod symbols;
pub mod use_shape;
pub mod value;

use self::conflicts::{Conflict, Met};
use self::coverage::{Cover, CoverInputs, Kept, Required, required};
use self::entities::EntityRule;
use self::env::{Cx, Endpoint, Env, Role, UNKNOWN_ATTRS};
use self::export::{
    ExportInputs, ExportRow, ExportRule, Shape, SlotRule, Walk, binds_handed, module_scope_imports,
};
use self::labels::{Cell, Domain, Export, Field, FieldKind, Labels};
use self::offers::Offers;
use self::plan::{
    CoreBasesPlan, EdgesPlan, ModePlan, NodePlan, Plan, RulePlan, SetValue, UnknownRefsPlan,
    VerdictPlan, check_columns,
};
use self::selector::{Compiler, EdgeField, EndField, Node, Operand, Reading, Ref};
use self::signature::Signature;
use self::staged::{Staged, truth};
use self::strings::{RuleStrings, Strings};
use self::symbols::page::{self, ClassTrace, FocusSymbols};
use self::symbols::{KindSets, SymbolFacts};
use self::use_shape::UseShape;
use self::value::{Truth, Value, any_of, render};
use super::Link;
use super::intern::{EMPTY, Sid};
use super::paths::longest_prefix;
use super::scope::{Res, ctx};
use rayon::prelude::*;
use rustc_hash::{FxHashMap, FxHashSet};
use std::hash::Hash;
use std::sync::OnceLock;
use std::sync::atomic::{AtomicU64, Ordering};

/// Where a focused judgment (`Rules::from_focus`) takes its symbol facts and kinds.
pub enum FocusKinds {
    /// Built over the whole link, as `from_paths` builds them; with `trace`, the judgment keeps
    /// what the focused index stores beside them (`Rules::symbol_page`).
    Build { trace: bool },
    /// The focused index's symbol page, opened over the selection's rows (`symbols::page`).
    Opened(Box<FocusSymbols>),
}

/// What a focused judgment's patch writes of the symbol page (`Rules::symbol_page`).
enum FocusPage {
    /// Facts built over the whole link, and what building them saw.
    Built(ClassTrace),
    /// The index's page with the selection's rows made again.
    Patched(page::Patch),
}

/// What an export module hands out by import, as `handout_zones` reads it.
pub enum Handed {
    /// Its `__all__` cannot be read, or a handed import did not resolve.
    Unknown,
    /// The modules the handed names come from: a graph module with its place, or a namespace
    /// directory with none.
    From(Vec<(Sid, Option<u32>)>),
}

/// An error for an edge id past the link's edges, so a bad id from a caller is an error and
/// not a panic.
fn known_edge(link: &Link, id: u32) -> Result<(), String> {
    if id as usize >= link.edges.len() {
        return Err(format!("no edge {id} in the link"));
    }
    Ok(())
}

/// The longest dotted prefix of `name` that is a graph module, and its place
/// (`GraphIndex.find_module`).
fn longest_module(
    it: Strings<'_>,
    module_at: &FxHashMap<Sid, u32>,
    name: &str,
) -> Option<(Sid, u32)> {
    let found = longest_prefix(name, |head| {
        let sid = it.get(head)?;
        module_at.get(&sid).map(|&at| (sid, at))
    });
    found.map(|(_, module)| module)
}

/// The longest dotted prefix of a first-party name that is a graph module or a directory without
/// `__init__.py` (`directories`: their ids, a directory two graph modules place apart included),
/// with the graph module's place.
fn name_owner(
    it: Strings<'_>,
    module_at: &FxHashMap<Sid, u32>,
    directories: &FxHashSet<Sid>,
    name: &str,
) -> Option<(Sid, Option<u32>)> {
    let found = longest_prefix(name, |head| {
        let sid = it.get(head)?;
        if let Some(&at) = module_at.get(&sid) {
            return Some((sid, Some(at)));
        }
        directories.contains(&sid).then_some((sid, None))
    });
    found.map(|(_, owner)| owner)
}

/// The core shapes a class has by a base or a metaclass (`exports.SHAPE_BASES`), as sets: a
/// lineage is tested against each.
pub struct CoreBases {
    pub abc_metas: Vec<String>,
    pub shapes: Vec<(String, FxHashSet<String>)>,
}

impl CoreBases {
    fn new(plan: &CoreBasesPlan) -> CoreBases {
        CoreBases {
            abc_metas: plan.abc_metas.clone(),
            shapes: plan
                .bases
                .iter()
                .map(|(name, bases)| (name.clone(), bases.iter().cloned().collect()))
                .collect(),
        }
    }
}

/// What a rule decides for one destination of one edge (`rules.base.Judgment`).
#[derive(Clone, Copy, PartialEq, Eq, Debug, serde::Serialize, serde::Deserialize)]
pub enum Judgment {
    Clean,
    Unresolved,
    UnknownSelection,
    UnknownViolation,
    Violation,
    /// A signature slot with no usable type.
    UnknownType,
}

impl Judgment {
    const ALL: [Judgment; 6] = [
        Judgment::Clean,
        Judgment::Unresolved,
        Judgment::UnknownSelection,
        Judgment::UnknownViolation,
        Judgment::Violation,
        Judgment::UnknownType,
    ];

    /// The judgment a name in a plan names.
    fn named(name: &str) -> Result<Judgment, String> {
        Judgment::ALL
            .into_iter()
            .find(|judgment| judgment.name() == name)
            .ok_or_else(|| format!("a judgment the evaluator does not know: {name}"))
    }

    /// The judgment's name, its value in `rules.base.Judgment`.
    pub fn name(self) -> &'static str {
        match self {
            Judgment::Clean => "clean",
            Judgment::Unresolved => "unresolved",
            Judgment::UnknownSelection => "unknown-selection",
            Judgment::UnknownViolation => "unknown-violation",
            Judgment::Violation => "violation",
            Judgment::UnknownType => "unknown-type",
        }
    }
}

/// One destination of one edge a rule does not judge clean: what Python words its finding or
/// incomplete item from, with no judgment of its own.
#[derive(Clone, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct Row {
    pub edge: u32,
    /// The destination's place among the edge's destinations.
    pub target: u32,
    pub judgment: Judgment,
    /// The identity columns, rendered as `rules.base.project` renders them, for a judgment the
    /// rule words as a finding (`Judged::identified`); else empty.
    pub identity: Vec<String>,
    /// The source module (the finding's owner module) and the destination's module.
    pub src_module: Sid,
    pub dst_module: Option<Sid>,
    pub words: Words,
}

/// What a message names of one destination besides its edge and modules: the dotted names of
/// the two ends (`Endpoint.symbol`), the edge's label (`edge.label`), the refs the judgment
/// read as unknown, joined as the message names them (empty for any other judgment), the
/// export name that hands the edge's origin to its source, for a rule that asks (`offers.rs`),
/// and the edge's origins, the dotted names it resolves to joined by commas, for a rule that asks.
#[derive(PartialEq, Eq, Clone, serde::Serialize, serde::Deserialize)]
pub struct Words {
    pub src_symbol: Option<String>,
    pub dst_symbol: Option<String>,
    pub label: String,
    pub unknown: String,
    pub offer: Option<String>,
    pub origin: Option<String>,
}

impl Words {
    fn of(env: &Env, unknown: String) -> Words {
        let cx = env.cx;
        Words {
            src_symbol: cx
                .symbol_text(env.src.symbol)
                .map(std::borrow::Cow::into_owned),
            dst_symbol: cx
                .symbol_text(env.dst.symbol)
                .map(std::borrow::Cow::into_owned),
            label: render(&evaluate_ref(Ref::Edge(EdgeField::Label), env)),
            unknown,
            offer: None,
            origin: None,
        }
    }
}

/// A rule's identity columns, and the judgments whose rows Python words as findings: only their
/// rows carry the identity, so an identity column is read where a finding needs it.
pub struct Identity {
    fields: Vec<Ref>,
    identified: Vec<Judgment>,
}

impl Identity {
    fn new(
        compiler: &Compiler,
        fields: &[Vec<String>],
        identified: &[String],
    ) -> Result<Identity, String> {
        Ok(Identity {
            fields: fields.iter().map(|path| compiler.reference(path)).collect(),
            identified: identified
                .iter()
                .map(|name| Judgment::named(name))
                .collect::<Result<Vec<_>, String>>()?,
        })
    }

    /// The identity of a row of `judgment` in `env`, rendered as `rules.base.project` renders
    /// it; empty for a judgment Python words as no finding.
    fn of(&self, judgment: Judgment, env: &Env) -> Vec<String> {
        if !self.identified.contains(&judgment) {
            return Vec::new();
        }
        self.columns(env)
    }

    fn columns(&self, env: &Env) -> Vec<String> {
        self.fields
            .iter()
            .map(|field| render(&evaluate_ref(*field, env)))
            .collect()
    }

    fn reads_ordinal(&self) -> bool {
        self.fields.iter().any(|field| is_ordinal(*field))
    }
}

/// What a row of a reach or cycle rule names besides its edge and source: its identity, its
/// destination's module and its words.
#[derive(PartialEq, Eq)]
pub struct Named {
    pub identity: Vec<String>,
    pub dst_module: Option<Sid>,
    pub words: Words,
}

impl Named {
    fn of(identity: Vec<String>, env: &Env) -> Named {
        Named {
            identity,
            dst_module: env.dst.module,
            words: Words::of(env, String::new()),
        }
    }
}

/// The refs a message names where a judgment reads them unknown: per selector, each ref once in
/// the selector's order, with its dotted text.
pub struct UnknownRefs {
    /// `from`, then `select`: an unknown selection names the first that reads an unknown.
    selection: Vec<Vec<(Ref, String)>>,
    /// `deny`, `allow`, `require`: an unknown violation names every one that reads an unknown.
    verdict: Vec<Vec<(Ref, String)>>,
}

impl UnknownRefs {
    fn new(compiler: &Compiler, plan: &UnknownRefsPlan) -> UnknownRefs {
        let groups = |groups: &[Vec<Vec<String>>]| {
            groups
                .iter()
                .map(|refs| {
                    refs.iter()
                        .map(|path| (compiler.reference(path), path.join(".")))
                        .collect()
                })
                .collect()
        };
        UnknownRefs {
            selection: groups(&plan.selection),
            verdict: groups(&plan.verdict),
        }
    }

    fn named(refs: &[(Ref, String)], env: &Env) -> String {
        refs.iter()
            .filter(|(field, _)| matches!(evaluate_ref(*field, env), Value::Unknown))
            .map(|(_, text)| text.as_str())
            .collect::<Vec<_>>()
            .join(", ")
    }

    /// The text a message of `judgment` names its unknown refs by.
    fn text(&self, judgment: Judgment, env: &Env) -> String {
        match judgment {
            Judgment::UnknownSelection => self
                .selection
                .iter()
                .map(|refs| Self::named(refs, env))
                .find(|named| !named.is_empty())
                .unwrap_or_default(),
            Judgment::UnknownViolation => self
                .verdict
                .iter()
                .map(|refs| Self::named(refs, env))
                .filter(|named| !named.is_empty())
                .collect::<Vec<_>>()
                .join(", "),
            _ => String::new(),
        }
    }
}

/// One compiled rule: its id, and its mode with what that mode reads.
pub struct Rule {
    pub id: String,
    pub kind: RuleKind,
    /// A rule over edges: its selectors by config key, read one by one by `explain edge:`.
    pub selectors: Vec<(String, Node)>,
}

/// A rule's mode (`RuleType.NATIVE_MODE`) and what it reads.
pub enum RuleKind {
    /// `decide` per destination, findings as rows.
    Judge(Judged),
    /// The search of a reach rule.
    Reach(Reach),
    /// The group pairs of a cycle rule.
    Cycle(Cycle),
    /// The whole check of an export rule.
    Export(ExportRule),
    /// The paths a coverage rule needs covered, and the identity of its findings.
    Coverage {
        covers: Vec<Cover>,
        identity: Vec<Ref>,
    },
    /// A layout rule's or an entity inventory's entities.
    Entities(EntityRule),
}

/// Which edges a rule over edges sees and how it selects them.
pub struct Edges {
    kinds: Vec<String>,
    include: u8,
    exclude: u8,
    role: Role,
    /// The selection, in the parts and order it is read.
    staged: Staged,
}

/// A rule judged per edge: edge, entrypoint, signature, use-shape and edge inventory rules.
pub struct Judged {
    edges: Edges,
    identity: Identity,
    unknown_refs: UnknownRefs,
    unless: Option<Node>,
    /// What a signature rule adds.
    signature: Option<Signature>,
    verdict: Verdict,
    /// Whether a reference edge is left to the import edge of its module with the same surface.
    uses_at_import: bool,
    /// Which rows the rule keeps by their offer (`offers.rs`); None keeps every row.
    offered: Option<bool>,
    /// Whether each row names its edge's origins.
    origins: bool,
}

/// How a judged rule decides a selected destination.
pub enum Verdict {
    /// `deny`, `allow` and `require`, all judged; with none, the selection is the finding.
    Predicates {
        deny: Option<Node>,
        allow: Option<Node>,
        require: Option<Node>,
    },
    /// An entrypoint rule with no predicate: a destination it does not export.
    DefaultAllow,
    UseShape(UseShape),
    /// An inventory over edges: a selected destination is the row.
    Inventory,
}

/// A reach rule (`ReachPrimitive`).
pub struct Reach {
    edges: Edges,
    identity: Identity,
    /// Its `from`.
    start: Option<Node>,
    deny: Option<Node>,
    unless: Option<Node>,
    /// The search goes on through a denied target.
    through_denied: bool,
}

/// A cycle rule (`CyclePrimitive`): its group field on each end.
pub struct Cycle {
    edges: Edges,
    identity: Identity,
    group: (Ref, Ref),
}

impl RuleKind {
    fn mode(&self) -> &'static str {
        match self {
            RuleKind::Judge(_) => "judge",
            RuleKind::Reach(_) => "reach",
            RuleKind::Cycle(_) => "cycle",
            RuleKind::Export(_) => "export",
            RuleKind::Coverage { .. } => "coverage",
            RuleKind::Entities(_) => "entities",
        }
    }
}

/// A module's place in a value column where reading the value meets a provider conflict, and
/// in the registry column where no registry holds the module.
pub const NO_PLACE: u32 = u32::MAX;

/// The place of `key` among `distinct`, added there when it is new, so places follow the order
/// keys are first seen.
pub fn place_of<K: Eq + Hash + Clone>(
    places: &mut FxHashMap<K, u32>,
    distinct: &mut Vec<K>,
    key: K,
) -> u32 {
    if let Some(&at) = places.get(&key) {
        return at;
    }
    let at = distinct.len() as u32;
    places.insert(key.clone(), at);
    distinct.push(key);
    at
}

/// `dst.exported`, the predicate of an entrypoint rule with none of its own.
const EXPORTED: Node = Node::Bare(Operand::Ref(Ref::Dst(EndField::Exported)));

/// Edges per parallel task.
const CHUNK: usize = 4096;

/// The id the next `Rules` gets (`Rules::id`).
static NEXT_RULES: AtomicU64 = AtomicU64::new(1);

/// What `Rules::prepare` found in one pass: per judged rule its rows, per (coverage rule, edge
/// cover) its kept destinations. `judge` and `coverage` take what they read out of it, so each
/// entry answers once; a call gives the same rows with it or without it. Only the `Rules` that
/// made it may take from it (`rules`). The pass's conflicts cannot be told to one rule, so each
/// rule taken meets all of them: a rule's set is a superset of its own, and the union over the
/// rules is the same as without it.
pub struct Prepared {
    pub label_hits: usize,
    pub address_stats: (usize, usize, bool),
    pub full: bool,
    pub chunks: Vec<(u32, Vec<u8>)>,
    pub visited: usize,
    pub previous: Vec<u8>,
    pub next: Vec<u8>,
    pub hits: usize,
    pub rebuilt: usize,
    pub edges_judged: usize,
    relations: Option<delta::relations::Relations>,
    pub restored: usize,
    pub counts: Vec<(String, usize)>,
    /// The id of the `Rules` that made it (`Rules::id`).
    rules: u64,
    rows: FxHashMap<usize, Result<Vec<Row>, String>>,
    kept: FxHashMap<(usize, usize), Vec<Kept>>,
    /// What the pass met.
    met: Vec<Conflict>,
}

impl Prepared {
    pub fn walk_inputs(&self) -> usize {
        self.relations
            .as_ref()
            .map(|r| r.source_names)
            .unwrap_or_default()
    }
    pub fn walks(&self) -> (usize, usize) {
        self.relations
            .as_ref()
            .map(|r| (r.updates, r.hits))
            .unwrap_or_default()
    }
    /// Compare complete ordered rows and cover contributions before any
    /// caller takes a batch, including negative and conflicting outcomes.
    pub fn same(&self, other: &Self) -> bool {
        self.rows == other.rows && self.kept == other.kept && self.met == other.met
    }

    /// Meets in `met` what the pass met.
    fn meet_in(&self, met: &Met) {
        for conflict in &self.met {
            met.meet(conflict.clone());
        }
    }

    /// An error unless the `Rules` with id `rules` made it: another plan's rows are no answer.
    fn check_made_by(&self, rules: u64) -> Result<(), String> {
        if self.rules != rules {
            return Err("prepared rows of other rules than the ones that read them".to_string());
        }
        Ok(())
    }

    /// The rows held for judged rule `index`, taken, with what the pass met. Only the `Rules`
    /// with id `rules` may take them.
    fn take_rows(
        &mut self,
        rules: u64,
        index: usize,
        met: &Met,
    ) -> Result<Option<Result<Vec<Row>, String>>, String> {
        self.check_made_by(rules)?;
        let Some(rows) = self.rows.remove(&index) else {
            return Ok(None);
        };
        self.meet_in(met);
        Ok(Some(rows))
    }

    /// The kept destinations held for edge cover `at` of coverage rule `index`, taken, with what
    /// the pass met. Only the `Rules` with id `rules` may take them.
    fn take_kept(
        &mut self,
        rules: u64,
        index: usize,
        at: usize,
        met: &Met,
    ) -> Result<Option<Vec<Kept>>, String> {
        self.check_made_by(rules)?;
        let Some(kept) = self.kept.remove(&(index, at)) else {
            return Ok(None);
        };
        self.meet_in(met);
        Ok(Some(kept))
    }
}

/// The tables of one run and its compiled rules.
pub struct Rules {
    pub path_cache: Vec<u8>,
    pub path_updates: usize,
    layout: String,
    pub journal: producers::Journal,
    pub emitted: OnceLock<Vec<String>>,
    pub delta: Option<producers::Base>,
    /// The graph's modules: each one's record, and each module's place.
    modules: Vec<Sid>,
    module_files: Vec<u32>,
    pub module_at: FxHashMap<Sid, u32>,
    /// The attr names that start with `src.` or `dst.`: an edge with one overrides its
    /// endpoints' labels.
    pub endpoint_keys: FxHashSet<Sid>,
    pub labels: Labels,
    /// `values[field][module]`: the value of each module field on each module.
    pub values: Vec<Vec<Cell>>,
    pub exports: Vec<Export>,
    /// Each export's name and `[shapes]` policy, by place.
    pub export_names: Vec<String>,
    pub export_shapes: Vec<usize>,
    pub shapes: Vec<Shape>,
    /// The base classes and metaclasses that make each core shape.
    pub core_bases: CoreBases,
    pub kind_names: Vec<String>,
    pub kind_sets: KindSets,
    facts: SymbolFacts,
    /// Per symbol assignment and field it sets, its candidate.
    symbol_assigns: Vec<usize>,
    pub rules: Vec<Rule>,
    levels: Vec<Level>,
    /// The declared fields' names, for a selector compiled at run time.
    field_names: Vec<String>,
    /// Each edge's ordinal, when something reads `edge.ordinal`.
    ordinals: Vec<u32>,
    pool: rayon::ThreadPool,
    /// Whether the config has a label that is a conflict only where it is read: every field a
    /// selector part names is then read before the part is judged (`staged.rs`).
    pub touch: bool,
    /// (field, module) whose value reads provider labels of the module that are set two ways.
    tainted: FxHashSet<(usize, u32)>,
    /// What labelling every module at `new` met: `conflicts` gives it with the rest.
    met_labelling: Vec<Conflict>,
    /// The link's edges every export rule reads, gathered for the first one.
    export_inputs: OnceLock<ExportInputs>,
    export_symbols: OnceLock<Vec<String>>,
    /// Every export's offers by origin, gathered for the first rule that asks for offers.
    offers: OnceLock<Offers>,
    /// What each export module hands out by import.
    pub handed: FxHashMap<Sid, Handed>,
    /// The ids of the directories without `__init__.py` an endpoint can name, clashes included.
    pub directory_ids: FxHashSet<Sid>,
    /// The id of the `unknown` attr key.
    pub unknown_attr: Sid,
    /// The strings the rules name that the link lacks (D253): the link is read-only here.
    pub strings: RuleStrings,
    /// The freeze id of the link the rules were made over (`Link::freeze`): `cx` reads no other.
    link_id: u64,
    /// An id no other `Rules` in this process has: two plans can share one link, and a
    /// `Prepared` answers only the plan that made it.
    id: u64,
    /// The first declared field that holds a zone.
    pub zone_field: Option<usize>,
    /// The field of `[roles] group`, when the config names one.
    pub group_field: Option<usize>,
    /// For a focused judgment (`from_focus`): the source modules whose edges every pass judges,
    /// in place of every candidate. Only the modules their edges read are labelled.
    focus: Option<Vec<Sid>>,
    /// For a focused judgment that keeps them: what its patch writes of the symbol page.
    focus_page: Option<FocusPage>,
}

fn role_of(name: &str) -> Result<Role, String> {
    match name {
        "origin" => Ok(Role::Origin),
        "surface" => Ok(Role::Surface),
        "via" => Ok(Role::Via),
        other => Err(format!(
            "a rule endpoint the evaluator does not know: {other}"
        )),
    }
}

fn field_kind(name: &str) -> FieldKind {
    match name {
        "set" => FieldKind::Set,
        "zone" => FieldKind::Zone,
        _ => FieldKind::Other,
    }
}

/// A level (`LevelSpec`): its group field and `select`, as entity reads.
pub struct Level {
    field: Ref,
    select: Option<Node>,
}

/// The plan's selectors compiled, before any label is read.
struct Compiled {
    /// The declared fields' names, which a compiled ref reads by place.
    names: Vec<String>,
    fields: Vec<Field>,
    exports: Vec<Export>,
    rules: Vec<Rule>,
    shapes: Vec<Shape>,
    levels: Vec<Level>,
    /// `[roles] group` when a rule keeps its rows by their offer: an offer reads each module's
    /// package (`offers.rs`), whether or not any selector names the field.
    offer_group: Option<Ref>,
}

impl Compiled {
    fn new(link: &Link, plan: &Plan) -> Result<Compiled, String> {
        let names: Vec<String> = plan.fields.iter().map(|field| field.name.clone()).collect();
        // The rules own no string yet: the plan compiles against the link's alone.
        let none = RuleStrings::over(&link.core.it);
        let entity = Compiler {
            fields: &names,
            it: none.with(&link.core.it),
            reading: Reading::Entity,
        };
        let edge = Compiler {
            fields: &names,
            it: none.with(&link.core.it),
            reading: Reading::Edge,
        };
        let mut fields = Vec::with_capacity(plan.fields.len());
        for field in &plan.fields {
            let domain = match &field.domain {
                None => None,
                Some(domain) => Some(Domain {
                    everywhere: domain.everywhere,
                    globs: domain
                        .globs
                        .iter()
                        .map(|glob| glob::Glob::new(glob))
                        .collect::<Result<_, _>>()?,
                    selector: entity.optional(&domain.selector)?,
                }),
            };
            fields.push(Field {
                name: field.name.clone(),
                kind: field_kind(&field.kind),
                on_symbol: field.on_symbol,
                provided: field.provided,
                domain,
            });
        }
        let exports = plan
            .exports
            .iter()
            .map(|export| Export::new(export, edge.optional(&export.audience)?))
            .collect::<Result<Vec<_>, String>>()?;
        let rules = plan
            .rules
            .iter()
            .map(|rule| Rules::compile(&edge, &entity, rule, &fields))
            .collect::<Result<Vec<_>, String>>()?;
        let shapes = plan
            .shapes
            .iter()
            .map(|shape| Shape::new(shape, &entity))
            .collect::<Result<Vec<_>, String>>()?;
        let levels = plan
            .levels
            .iter()
            .map(|level| {
                Ok(Level {
                    field: entity.reference(std::slice::from_ref(&level.group_by)),
                    select: entity.optional(&level.select)?,
                })
            })
            .collect::<Result<Vec<_>, String>>()?;
        let offered = plan
            .rules
            .iter()
            .any(|rule| matches!(&rule.mode, ModePlan::Judge(judge) if judge.offered.is_some()));
        let offer_group = match &plan.group {
            Some(group) if offered => Some(entity.reference(std::slice::from_ref(group))),
            _ => None,
        };
        Ok(Compiled {
            names,
            fields,
            exports,
            rules,
            shapes,
            levels,
            offer_group,
        })
    }

    /// The module fields a Python provider sets that anything compiled reads, sorted.
    fn provider_reads(&self) -> Vec<usize> {
        let mut refs = Vec::new();
        for rule in &self.rules {
            refs.extend(rule.refs());
        }
        let audiences = self
            .exports
            .iter()
            .filter_map(|export| export.audience.as_ref());
        let behaviors = self.shapes.iter().flat_map(Shape::reads);
        let domains = self
            .fields
            .iter()
            .filter_map(|field| field.domain.as_ref()?.selector.as_ref());
        let selects = self.levels.iter().filter_map(|level| level.select.as_ref());
        for node in audiences.chain(behaviors).chain(domains).chain(selects) {
            node.refs(&mut refs);
        }
        refs.extend(self.levels.iter().map(|level| level.field));
        refs.extend(self.offer_group);
        let mut out: Vec<usize> = refs
            .into_iter()
            .filter_map(Ref::field)
            .filter(|&field| self.fields[field].provided && !self.fields[field].on_symbol)
            .collect();
        out.sort_unstable();
        out.dedup();
        out
    }
}

impl Rules {
    pub fn symbol_counts(&self) -> (usize, usize) {
        self.facts.counts()
    }
    pub fn path_count(&self) -> usize {
        self.modules.len()
    }
    pub fn new(link: &Link, text: &str, threads: usize) -> Result<Rules, String> {
        Self::from_paths(
            link,
            text,
            threads,
            None,
            None,
            &|_| None,
            producers::Journal::default(),
        )
    }
    pub fn from_paths(
        link: &Link,
        text: &str,
        threads: usize,
        previous: Option<&[u8]>,
        delta: Option<producers::Base>,
        load: producers::Load<'_>,
        journal: producers::Journal,
    ) -> Result<Rules, String> {
        Self::build(link, text, threads, previous, delta, load, journal, None)
    }

    /// The modules a focused judgment of the edges of `sources` labels, in graph order
    /// (`focus.rs`).
    pub fn focus_modules(link: &Link, sources: &[Sid]) -> Result<Vec<Sid>, String> {
        if link.freeze_id().is_none() {
            return Err("rules read a frozen link: freeze it first".to_string());
        }
        let (modules, files) = Self::graph_modules(link);
        let hand_outs = focus::LinkHandOuts::new(link);
        Ok(focus::focus_modules(
            link, &modules, &files, sources, &hand_outs,
        ))
    }

    /// `focus_modules` before every view is installed: the hand-outs come from `hand_outs`, and
    /// the link need not be frozen, only its edge index built (`Link::build_unfrozen_index`).
    pub fn focus_modules_with(
        link: &Link,
        sources: &[Sid],
        hand_outs: &dyn focus::HandOuts,
    ) -> Vec<Sid> {
        let (modules, files) = Self::graph_modules(link);
        focus::focus_modules(link, &modules, &files, sources, hand_outs)
    }

    /// Labels `modules` only (`focus_modules` of `sources`) and judges only the edges of
    /// `sources`. The plan's modules are those, in graph order. The symbol facts and kinds come
    /// from `kinds`.
    pub fn from_focus(
        link: &Link,
        text: &str,
        threads: usize,
        modules: &FxHashSet<Sid>,
        sources: Vec<Sid>,
        kinds: FocusKinds,
    ) -> Result<Rules, String> {
        Self::build(
            link,
            text,
            threads,
            None,
            None,
            &|_| None,
            producers::Journal::default(),
            Some((modules, sources, kinds)),
        )
    }

    /// What a focused judgment's patch writes of the symbol page (`symbols::page::Page`): the
    /// page built over the whole link, or the index's with the selection's rows made again. None
    /// for a judgment that keeps no page (`FocusKinds::Build` with no trace).
    pub fn symbol_page(&self, link: &Link) -> Result<Option<page::Page>, String> {
        match &self.focus_page {
            None => Ok(None),
            Some(FocusPage::Built(trace)) => {
                page::built(link, &self.facts, &self.kind_sets, trace).map(Some)
            }
            Some(FocusPage::Patched(patch)) => patch.page().map(Some),
        }
    }

    #[expect(
        clippy::too_many_lines,
        clippy::too_many_arguments,
        reason = "the build steps in their order, sharing local state"
    )]
    fn build(
        link: &Link,
        text: &str,
        threads: usize,
        previous: Option<&[u8]>,
        delta: Option<producers::Base>,
        load: producers::Load<'_>,
        mut journal: producers::Journal,
        mut focus: Option<(&FxHashSet<Sid>, Vec<Sid>, FocusKinds)>,
    ) -> Result<Rules, String> {
        let Some(link_id) = link.freeze_id() else {
            return Err("rules read a frozen link: freeze it first".to_string());
        };
        let plan = Plan::parse(text)?;
        let (mut modules, mut module_files) = Self::graph_modules(link);
        if let Some((wanted, _, _)) = &focus {
            let kept: Vec<(Sid, u32)> = modules
                .iter()
                .copied()
                .zip(module_files.iter().copied())
                .filter(|(module, _)| wanted.contains(module))
                .collect();
            modules = kept.iter().map(|(module, _)| *module).collect();
            module_files = kept.iter().map(|(_, file)| *file).collect();
        }

        let kinds = focus
            .as_mut()
            .map(|(_, _, kinds)| std::mem::replace(kinds, FocusKinds::Build { trace: false }));
        let mut focus_page = None;
        let (facts, kind_sets) = if let Some(base) = &delta {
            journal.derive(link, base, load, &plan.kinds)?
        } else {
            match kinds {
                Some(FocusKinds::Opened(opened)) => {
                    if !plan
                        .kinds
                        .iter()
                        .map(|kind| &kind.name)
                        .eq(opened.kind_names())
                    {
                        return Err("the symbol page was opened under other kinds".to_string());
                    }
                    let (facts, sets, patch) = opened.split();
                    focus_page = Some(FocusPage::Patched(patch));
                    (facts, sets)
                }
                Some(FocusKinds::Build { trace: true }) => {
                    let mut trace = ClassTrace::default();
                    let facts = SymbolFacts::traced(link, Some(&mut trace));
                    let sets = facts.kind_sets(link, &plan.kinds);
                    focus_page = Some(FocusPage::Built(trace));
                    (facts, sets)
                }
                _ => {
                    let facts = SymbolFacts::new(link);
                    let sets = facts.kind_sets(link, &plan.kinds);
                    (facts, sets)
                }
            }
        };

        let compiled = Compiled::new(link, &plan)?;
        let read = compiled.provider_reads();
        let Compiled {
            names: field_names,
            fields,
            exports,
            rules,
            shapes,
            levels,
            offer_group: _,
        } = compiled;
        let it = &link.core.it;
        let module_names: Vec<&str> = modules.iter().map(|module| it.s(*module)).collect();
        plan.check_modules(&module_names)?;
        let paths: Vec<&str> = module_files
            .iter()
            .map(|file| &*link.core.facts.files[*file as usize].path)
            .collect();
        let (mut labels, path_cache, path_updates) =
            Labels::new(&plan, fields, &paths, &module_names, &exports, previous)?;
        // D43 and D54: Python sends the column of every field `reads` names, so this cannot fail.
        if let Some(&field) = read.iter().find(|&&field| !labels.columns[field]) {
            return Err(format!(
                "the rule plan reads field {}, which a provider sets, but holds no column for it",
                labels.fields[field].name
            ));
        }
        let symbol_assigns: Vec<usize> = (0..labels.assigns.len())
            .filter(|at| labels.assigns[*at].symbols.is_some())
            .collect();
        for &at in &symbol_assigns {
            let names: Vec<String> = (0..labels.fields.len())
                .filter(|field| labels.fields[*field].kind == FieldKind::Zone)
                .flat_map(|field| labels.assigns[at].sets_of(field))
                .filter_map(|value| match value {
                    SetValue::Text(text) | SetValue::Other(text, _) => Some(text.clone()),
                    SetValue::Bool(flag) => Some(if *flag { "True" } else { "False" }.to_string()),
                    SetValue::Items(_) => None,
                })
                .collect();
            for name in names {
                labels.zones.code(&name);
            }
        }
        let module_at = modules
            .iter()
            .enumerate()
            .map(|(at, module)| (*module, at as u32))
            .collect();
        let reads_ordinal = rules.iter().any(Rule::reads_ordinal)
            || exports.iter().any(|export| {
                export
                    .audience
                    .as_ref()
                    .is_some_and(|node| node.reads(is_ordinal))
            });
        let pool = rayon::ThreadPoolBuilder::new()
            .num_threads(threads)
            .build()
            .map_err(|error| error.to_string())?;
        // A name can stop at a directory without `__init__.py`; each gets an id an endpoint holds.
        let mut directories: Vec<&str> = labels.namespaces.keys().map(AsRef::as_ref).collect();
        directories.extend(labels.namespace_clashes.iter().map(AsRef::as_ref));
        directories.sort_unstable();
        let mut strings = RuleStrings::over(&link.core.it);
        let directory_ids: FxHashSet<Sid> = directories
            .into_iter()
            .map(|name| strings.intern(&link.core.it, name))
            .collect();
        let unknown_attr = strings.intern(&link.core.it, UNKNOWN_ATTRS);
        let endpoint_keys = if delta.is_some() {
            FxHashSet::default()
        } else {
            Self::endpoint_keys(link)
        };
        journal.valid &= path_updates == 0 || journal.relist();
        let old = (journal.valid && !journal.relist())
            .then(|| load(8))
            .flatten();
        let saved = old
            .as_deref()
            .and_then(delta::pages::unpack::<producers::Origins>);
        if delta.is_some() && saved.is_none() {
            journal.origins_built = true;
            journal.valid &= journal.relist();
        }
        let handed = Self::handed(
            link,
            strings.with(&link.core.it),
            &module_at,
            &directory_ids,
            &labels,
            saved.as_ref().map(|prior| (prior, &journal.dirty)),
            focus.is_some(),
        );
        let zone_field =
            (0..labels.fields.len()).find(|&field| labels.fields[field].kind == FieldKind::Zone);
        let group_field = plan
            .group
            .as_ref()
            .and_then(|group| field_names.iter().position(|name| name == group));
        // An offer indexes the group's module column; a symbol field has none (the config refuses it).
        if let Some(field) = group_field
            && labels.fields[field].on_symbol
        {
            return Err(format!(
                "[roles] group {} lives on symbols; the group is a module's package",
                labels.fields[field].name
            ));
        }
        let mut out = Rules {
            layout: plan.modules,
            path_cache,
            path_updates,
            delta,
            journal,
            emitted: OnceLock::new(),
            link_id,
            id: NEXT_RULES.fetch_add(1, Ordering::Relaxed),
            endpoint_keys,
            modules,
            module_files,
            module_at,
            labels,
            values: Vec::new(),
            exports,
            export_names: plan
                .exports
                .iter()
                .map(|export| export.name.clone())
                .collect(),
            export_shapes: plan.exports.iter().map(|export| export.shape).collect(),
            shapes,
            core_bases: CoreBases::new(&plan.core_bases),
            kind_names: plan.kinds.iter().map(|kind| kind.name.clone()).collect(),
            kind_sets,
            facts,
            symbol_assigns,
            rules,
            levels,
            field_names,
            ordinals: Vec::new(),
            pool,
            touch: false,
            tainted: FxHashSet::default(),
            met_labelling: Vec::new(),
            export_inputs: OnceLock::new(),
            export_symbols: OnceLock::new(),
            offers: OnceLock::new(),
            handed,
            directory_ids,
            unknown_attr,
            strings,
            zone_field,
            group_field,
            focus: focus.map(|(_, sources, _)| sources),
            focus_page,
        };
        out.tainted = out.provider_reads();
        out.restore_columns(link, load, saved)?;
        out.touch = !out.tainted.is_empty() || !out.contested_fields().is_empty();
        if reads_ordinal {
            out.ordinals = ordinals(link, &plan.repeats);
        }
        Ok(out)
    }

    /// The names of the module fields a Python provider sets that the plan's compiled selectors,
    /// identities, groups, covers, audiences, shapes, domains and levels read (D54): the columns
    /// the plan must then hold. The plan's own columns are not read.
    pub fn reads(link: &Link, text: &str) -> Result<Vec<String>, String> {
        let plan = Plan::parse(text)?;
        let compiled = Compiled::new(link, &plan)?;
        Ok(compiled
            .provider_reads()
            .into_iter()
            .map(|field| compiled.fields[field].name.clone())
            .collect())
    }

    /// Every attr name of any edge, refinements included, that starts with `src.` or `dst.`.
    fn endpoint_keys(link: &Link) -> FxHashSet<Sid> {
        let edges = &link.edges;
        let refined = edges
            .refined
            .values()
            .flat_map(|refinement| refinement.attrs.iter());
        let keys: FxHashSet<Sid> = edges
            .attrs
            .iter()
            .chain(refined)
            .map(|(key, _)| *key)
            .collect();
        let it = &link.core.it;
        keys.into_iter()
            .filter(|key| {
                let name = it.s(*key);
                name.starts_with("src.") || name.starts_with("dst.")
            })
            .collect()
    }

    /// What each export module hands out, read once: the modules its
    /// run-time imports of handed names and its `rebind` edges come from. A type-only or test import hands
    /// nothing out, and a third-party name has no zone.
    fn handed(
        link: &Link,
        it: Strings<'_>,
        module_at: &FxHashMap<Sid, u32>,
        directories: &FxHashSet<Sid>,
        labels: &Labels,
        saved: Option<(&producers::Origins, &FxHashSet<Sid>)>,
        focused: bool,
    ) -> FxHashMap<Sid, Handed> {
        // A focused judgment reads the hand-outs of labelled modules only.
        let modules: Vec<(Sid, bool)> = link
            .hand_outs
            .iter()
            .filter(|(module, _)| !focused || module_at.contains_key(*module))
            .map(|(module, found)| (*module, found.unread))
            .collect();
        let mut out = FxHashMap::default();
        for (module, unread) in modules {
            let handed = if let Some((prior, dirty)) = saved
                && !dirty.contains(&module)
                && let Some(previous) = prior.lookup(module, it, module_at)
            {
                previous
            } else if unread {
                Handed::Unknown
            } else {
                Self::handed_from(link, it, module_at, directories, labels, module)
            };
            out.insert(module, handed);
        }
        out
    }

    /// The modules the run-time imports of an export module's handed names come from, each once,
    /// in first-seen order; unknown when one of those imports did not resolve, or a first-party
    /// name no module answers for.
    fn handed_from(
        link: &Link,
        it: Strings<'_>,
        module_at: &FxHashMap<Sid, u32>,
        directories: &FxHashSet<Sid>,
        labels: &Labels,
        module: Sid,
    ) -> Handed {
        let kinds: Vec<Sid> = ["import", "rebind"]
            .iter()
            .filter_map(|kind| link.kind_sid(kind))
            .collect();
        let rebind = link.kind_sid("rebind");
        let bindings: Vec<_> = kinds
            .iter()
            .flat_map(|&kind| module_scope_imports(link, kind, module))
            .collect();
        let found = &link.hand_outs[&module];
        // Each target's name, and whether its import is third party.
        let mut targets: Vec<(String, bool)> = Vec::new();
        for b in bindings {
            if b.context & (ctx::TYPE_ONLY | ctx::TEST) != 0 {
                continue;
            }
            if !binds_handed(found, &b) {
                continue;
            }
            let res = b.res;
            if res == Res::Unresolved {
                return Handed::Unknown;
            }
            for target in &b.targets {
                // A rebind of a class's member (`Kind = Model.Kind`) hands out the member, not
                // the module it is defined in: no capability by what it hands out.
                if Some(b.kind) == rebind && it.s(target.s).contains('.') {
                    continue;
                }
                targets.push((link.core.ent_text(*target), res == Res::External));
            }
        }
        let mut from = Vec::new();
        let mut seen: FxHashSet<Sid> = FxHashSet::default();
        for (target, external) in targets {
            let Some(owner) = Self::handed_owner(it, module_at, directories, labels, &target)
            else {
                if external {
                    continue;
                }
                return Handed::Unknown;
            };
            if seen.insert(owner.0) {
                from.push(owner);
            }
        }
        Handed::From(from)
    }

    /// The longest dotted prefix of a handed name that is a graph module or a namespace
    /// directory, with the graph module's place. None when there is
    /// none, or when a directory two graph modules place apart comes first.
    fn handed_owner(
        it: Strings<'_>,
        module_at: &FxHashMap<Sid, u32>,
        directories: &FxHashSet<Sid>,
        labels: &Labels,
        name: &str,
    ) -> Option<(Sid, Option<u32>)> {
        let owner = name_owner(it, module_at, directories, name)?;
        if owner.1.is_none() && labels.namespace_clashes.contains(it.s(owner.0)) {
            return None;
        }
        Some(owner)
    }

    /// The modules with a file of the repo, in the module index's order.
    fn graph_modules(link: &Link) -> (Vec<Sid>, Vec<u32>) {
        let index = &link.core.index;
        let mut modules = Vec::new();
        let mut files = Vec::new();
        for module in &index.modules {
            let file = index.path_of[module];
            if !index.site[file as usize] {
                modules.push(*module);
                files.push(file);
            }
        }
        (modules, files)
    }

    #[expect(
        clippy::too_many_lines,
        reason = "the build steps in their order, sharing local state"
    )]
    fn compile(
        edge: &Compiler,
        entity: &Compiler,
        plan: &RulePlan,
        fields: &[Field],
    ) -> Result<Rule, String> {
        let edges = |found: &EdgesPlan| -> Result<Edges, String> {
            let selection = edge.nodes(&found.selection)?;
            Ok(Edges {
                kinds: found.kinds.clone(),
                include: found.include,
                exclude: found.exclude,
                role: role_of(&found.endpoint)?,
                staged: Staged::new(&selection, fields),
            })
        };
        let kind = match &plan.mode {
            ModePlan::Judge(found) => RuleKind::Judge(Judged {
                edges: edges(&found.edges)?,
                identity: Identity::new(edge, &found.identity, &found.identified)?,
                unknown_refs: UnknownRefs::new(edge, &found.unknown_refs),
                unless: edge.optional(&found.unless)?,
                signature: found.signature.as_ref().map(|signature| Signature {
                    unknown_types: signature.unknown_types.clone(),
                    annotation: edge.it.get("annotation"),
                }),
                verdict: match &found.verdict {
                    VerdictPlan::Predicates {
                        deny,
                        allow,
                        require,
                    } => Verdict::Predicates {
                        deny: edge.optional(deny)?,
                        allow: edge.optional(allow)?,
                        require: edge.optional(require)?,
                    },
                    VerdictPlan::DefaultAllow => Verdict::DefaultAllow,
                    VerdictPlan::UseShape(shapes) => Verdict::UseShape(UseShape {
                        allow: shapes.allow.clone(),
                        deny: shapes.deny.clone(),
                        flow: shapes.flow.then(|| edge.it.get("flow_shape")),
                    }),
                    VerdictPlan::Inventory => Verdict::Inventory,
                },
                uses_at_import: found.uses_at_import,
                offered: found.offered,
                origins: found.origins,
            }),
            ModePlan::Reach(found) => RuleKind::Reach(Reach {
                edges: edges(&found.edges)?,
                identity: Identity::new(edge, &found.identity, &found.identified)?,
                start: edge.optional(&found.start)?,
                deny: edge.optional(&found.deny)?,
                unless: edge.optional(&found.unless)?,
                through_denied: found.through_denied,
            }),
            ModePlan::Cycle(found) => {
                let path = |root: &str| [root.to_string(), found.group.clone()];
                RuleKind::Cycle(Cycle {
                    edges: edges(&found.edges)?,
                    identity: Identity::new(edge, &found.identity, &found.identified)?,
                    group: (edge.reference(&path("src")), edge.reference(&path("dst"))),
                })
            }
            ModePlan::Export(found) => {
                let start = edge.optional(&found.export.start)?;
                let slot_rules = found
                    .export
                    .slot_owners
                    .iter()
                    .zip(&found.export.slot_policies)
                    .map(|(owner, policy)| {
                        Ok(SlotRule {
                            scope: edge.optional(owner)?,
                            rest: edge.optional(&policy.rest)?,
                            role: role_of(&policy.endpoint)?,
                            include: policy.include,
                            exclude: policy.exclude,
                        })
                    })
                    .collect::<Result<Vec<_>, String>>()?;
                RuleKind::Export(ExportRule::new(
                    &found.export,
                    &found.identity,
                    entity,
                    start,
                    slot_rules,
                ))
            }
            ModePlan::Coverage(found) => RuleKind::Coverage {
                covers: found
                    .covers
                    .iter()
                    .map(|cover| Cover::new(cover, edge, entity, fields))
                    .collect::<Result<Vec<_>, String>>()?,
                identity: found
                    .identity
                    .iter()
                    .map(|path| entity.reference(path))
                    .collect(),
            },
            ModePlan::Entities(found) => RuleKind::Entities(EntityRule::new(found, entity)?),
        };
        Ok(Rule {
            id: plan.id.clone(),
            kind,
            selectors: plan
                .selectors
                .iter()
                .map(|(name, node)| Ok((name.clone(), edge.node(node)?)))
                .collect::<Result<Vec<_>, String>>()?,
        })
    }

    /// The file id of graph module `at`.
    pub fn module_file(&self, at: u32) -> u32 {
        self.module_files[at as usize]
    }

    // The helpers below read a link an entry point already checked (`own` or `cx`); they run
    // per row, so they are no entry point of their own.
    fn module_path<'l>(&self, link: &'l Link, at: u32) -> &'l str {
        &link.core.facts.files[self.module_file(at) as usize].path
    }

    fn module_name<'l>(&self, link: &'l Link, at: u32) -> &'l str {
        link.core.it.s(self.modules[at as usize])
    }

    pub fn ordinal(&self, id: u32) -> u32 {
        self.ordinals.get(id as usize).copied().unwrap_or(0)
    }

    /// Whether a symbol (none for a module) belongs to an export past its paths: a listed symbol
    /// when the export names them, else by class when it decides by class, else always.
    fn export_member(&self, link: &Link, export: &Export, symbol: Option<&str>) -> Truth {
        if !export.symbols.is_empty() {
            let listed =
                symbol.is_some_and(|symbol| export.symbols.iter().any(|name| name == symbol));
            return if listed { Truth::True } else { Truth::False };
        }
        if export.subclass_of.is_empty() {
            return Truth::True;
        }
        match symbol {
            None => Truth::False,
            Some(symbol) => self.member_by_class(link, &export.subclass_of, symbol),
        }
    }

    /// Whether a symbol belongs to an export that decides by class, past the path test: a listed
    /// base itself or a class that inherits one; unknown when a base on the way up did not
    /// resolve.
    fn member_by_class(&self, link: &Link, bases: &[String], symbol: &str) -> Truth {
        if bases.iter().any(|base| base == symbol) {
            return Truth::True;
        }
        let (ancestors, complete) = self.facts.ancestors(link, symbol);
        if bases.iter().any(|base| ancestors.contains(base.as_str())) {
            return Truth::True;
        }
        if complete {
            Truth::False
        } else {
            Truth::Unknown
        }
    }

    /// The kinds a rule reads as interned names, in its order; every kind when it names none.
    fn kind_sids(link: &Link, rule: &Edges) -> Vec<Sid> {
        if rule.kinds.is_empty() {
            return link.kind_order();
        }
        known_kinds(link, &rule.kinds).unwrap_or_default()
    }

    /// `link`, when it is the frozen link these rules were made over (its freeze id), never
    /// another snapshot's, and its string table has not grown since: the rules' own ids start
    /// where the link's ended. Every entry point that reads the link starts here or at `cx`.
    fn own<'a>(&self, link: &'a Link) -> Result<&'a Link, String> {
        if link.freeze_id() != Some(self.link_id) {
            return Err(
                "these rules were made over another link than the one they read".to_string(),
            );
        }
        if !self.strings.over_whole(&link.core.it) {
            return Err("the link the rules read grew after the rules were made".to_string());
        }
        Ok(link)
    }

    /// What every judgment reads: these rules over their own link (`own`), and what the call
    /// meets in `met`.
    pub(crate) fn cx<'a>(&'a self, link: &'a Link, met: &'a Met) -> Result<Cx<'a>, String> {
        Ok(Cx {
            link: self.own(link)?,
            rules: self,
            strings: &self.strings,
            met,
        })
    }

    /// The edges a rule sees, in id order: of a focused judgment, only those of its sources.
    fn candidates(&self, link: &Link, rule: &Edges) -> Vec<u32> {
        let Some(kinds) = known_kinds(link, &rule.kinds) else {
            return Vec::new();
        };
        let Some(sources) = &self.focus else {
            return link.candidates(&kinds, rule.include, rule.exclude);
        };
        let mut out: Vec<u32> = Vec::new();
        for &module in sources {
            if kinds.is_empty() {
                out.extend(link.index.source_rows(module));
                continue;
            }
            for &kind in &kinds {
                out.extend_from_slice(link.index.module_ids(kind, module));
            }
        }
        out.retain(|&id| link.sees(id, rule.include, rule.exclude));
        out.sort_unstable();
        out.dedup();
        out
    }

    /// The source modules of a focused judgment, None for a whole one.
    fn focus_sources(&self) -> Option<&[Sid]> {
        self.focus.as_deref()
    }

    /// Runs `judge` over every candidate of a rule, chunk by chunk on the pool, and returns what
    /// each chunk found in id order.
    fn over_candidates<'a, T: Send>(
        &'a self,
        cx: Cx<'a>,
        ids: &[u32],
        judge: impl Fn(&Cx<'a>, u32, &mut Vec<Endpoint<'a>>, &mut Vec<T>) + Sync,
    ) -> Vec<T> {
        let chunks: Vec<&[u32]> = ids.chunks(CHUNK).collect();
        let found: Vec<Vec<T>> = self.pool.install(|| {
            chunks
                .par_iter()
                .map(|chunk| {
                    let mut dsts = Vec::with_capacity(2);
                    let mut out = Vec::new();
                    for &id in *chunk {
                        judge(&cx, id, &mut dsts, &mut out);
                    }
                    out
                })
                .collect()
        });
        found.into_iter().flatten().collect()
    }

    /// The environment of destination `target` of edge `id`, as `role` reads its destinations.
    fn env_at(cx: Cx<'_>, role: Role, id: u32, target: u32) -> Env<'_> {
        let mut dsts = Vec::with_capacity(2);
        cx.dst_endpoints(id, role, &mut dsts);
        Env::new(cx, Some(id), cx.src_endpoint(id), dsts[target as usize])
    }

    /// `rows`, which come grouped by edge in id order, with the edges in the order rule `id`
    /// judges them; an edge's rows keep their order.
    fn in_rule_order<T>(
        link: &Link,
        id: &str,
        rule: &Edges,
        rows: Vec<T>,
        edge_of: impl Fn(&T) -> u32,
    ) -> Result<Vec<T>, String> {
        let mut edges: Vec<u32> = rows.iter().map(&edge_of).collect();
        edges.dedup();
        let kinds = Self::kind_sids(link, rule);
        let order = link
            .rule_order(&edges, &kinds)
            .ok_or_else(|| format!("rule {id}: an edge whose kind is not among its kinds"))?;
        Ok(in_order(rows, &edges, &order, edge_of))
    }

    /// Every destination of every candidate edge that rule `index` does not judge clean, in rule
    /// order (`Link::rule_order`); a rule with `offered` keeps the rows its offer selects.
    /// `prepared` holds what `prepare` found; the rows it holds for the rule are taken from it.
    pub fn judge(
        &self,
        link: &Link,
        met: &Met,
        index: usize,
        prepared: Option<&mut Prepared>,
    ) -> Result<Vec<Row>, String> {
        let link = self.own(link)?;
        if let Some(held) = prepared
            && let Some(rows) = held.take_rows(self.id, index, met)?
        {
            return rows;
        }
        Self::kept_rows(self.judged(link, met, index, None))
    }

    /// (destination, offer, kept, unresolved) of each row rule `index` judges at edge `edge`
    /// before its `offered` keeps some: what `explain edge:` says of a row the offer drops, and
    /// whether the row is kept because its end did not resolve. Empty for a rule with no `offered`.
    pub fn edge_offers(
        &self,
        link: &Link,
        met: &Met,
        index: usize,
        edge: u32,
    ) -> Result<Vec<EdgeOffer>, String> {
        let link = self.own(link)?;
        known_edge(link, edge)?;
        let (rows, offered) = self.judged(link, met, index, Some(edge))?;
        let Some(wanted) = offered else {
            return Ok(Vec::new());
        };
        Ok(rows
            .into_iter()
            .filter(|row| row.edge == edge)
            .map(|row| {
                let kept = keeps(wanted, &row);
                let unresolved = row.judgment == Judgment::Unresolved;
                (row.target, row.words.offer, kept, unresolved)
            })
            .collect())
    }

    /// What export rule `index` reports, in order.
    pub fn export(&self, link: &Link, met: &Met, index: usize) -> Result<Vec<ExportRow>, String> {
        let cx = self.cx(link, met)?;
        let (_, export) = self.rule_as(index, "export", |kind| match kind {
            RuleKind::Export(found) => Some(found),
            _ => None,
        })?;
        let inputs = self
            .export_inputs
            .get_or_init(|| ExportInputs::read(self, cx.link));
        Ok(Walk::new(cx, export, inputs).run())
    }

    /// The path globs of the policy that match no graph module's path, as (list, entry, glob):
    /// `match` and `except_paths` of an `[[assign]]`, `exports` and `zones` for their `paths`.
    /// Entry and glob are places in the config's order; the config words a stale name.
    pub fn unmatched_globs(
        &self,
        link: &Link,
    ) -> Result<Vec<(&'static str, usize, usize)>, String> {
        let link = self.own(link)?;
        let paths: Vec<&str> = (0..self.modules.len() as u32)
            .map(|at| self.module_path(link, at))
            .collect();
        let mut out = Vec::new();
        let mut push = |list: &'static str, entry: usize, matched: Vec<bool>| {
            for (glob, found) in matched.into_iter().enumerate() {
                if !found {
                    out.push((list, entry, glob));
                }
            }
        };
        for (entry, assign) in self.labels.assigns.iter().enumerate() {
            let (matches, excluded) = assign.globs_matched(&paths);
            push("match", entry, matches);
            push("except_paths", entry, excluded);
        }
        for (entry, export) in self.exports.iter().enumerate() {
            push("exports", entry, export.globs_matched(&paths));
        }
        let zones = self.labels.zones.globs_matched(&paths);
        for (entry, matched) in zones.into_iter().enumerate() {
            push("zones", entry, matched);
        }
        Ok(out)
    }

    /// Every name kind `name` holds, sorted.
    pub fn kind_members(&self, name: &str) -> Result<Vec<String>, String> {
        let kind = self
            .kind_names
            .iter()
            .position(|known| known == name)
            .ok_or_else(|| format!("no kind {name}"))?;
        let mut out = self.kind_sets.members(Some(kind));
        out.sort();
        Ok(out)
    }

    /// The paths coverage rule `index` needs covered, from the witnesses Python gathered for its
    /// rule covers (`CoverInputs`; an edge cover's entry is ignored).
    pub fn coverage(
        &self,
        link: &Link,
        met: &Met,
        index: usize,
        inputs: CoverInputs,
        mut prepared: Option<&mut Prepared>,
    ) -> Result<Required, String> {
        let cx = self.cx(link, met)?;
        let (id, covers) = self.rule_as(index, "coverage", |kind| match kind {
            RuleKind::Coverage { covers, .. } => Some(covers),
            _ => None,
        })?;
        if inputs.len() != covers.len() {
            return Err(format!(
                "coverage rule {id} has {} covers, the call {}",
                covers.len(),
                inputs.len()
            ));
        }
        let mut kept = Vec::with_capacity(covers.len());
        for (at, cover) in covers.iter().enumerate() {
            kept.push(if matches!(cover, Cover::Edges { .. }) {
                let held = match prepared.as_deref_mut() {
                    Some(held) => held.take_kept(self.id, index, at, met)?,
                    None => None,
                };
                held.unwrap_or_else(|| self.cover_kept(cx, cover))
            } else {
                Vec::new()
            });
        }
        if let Some(p) = prepared
            && p.relations.is_some()
        {
            return Self::cover_delta(cx, covers, inputs, kept, p);
        }
        Ok(required(cx, covers, &inputs, &kept))
    }

    /// Rule `index`'s id and what its mode reads, when `pick` finds the mode `mode` names.
    fn rule_as<'s, T>(
        &'s self,
        index: usize,
        mode: &str,
        pick: impl Fn(&'s RuleKind) -> Option<&'s T>,
    ) -> Result<(&'s str, &'s T), String> {
        let rule = self
            .rules
            .get(index)
            .ok_or_else(|| format!("no rule {index} in the plan"))?;
        let found = pick(&rule.kind).ok_or_else(|| {
            format!(
                "rule {} is planned as {}, not {mode}",
                rule.id,
                rule.kind.mode()
            )
        })?;
        Ok((&rule.id, found))
    }

    /// A selector Python hands over at run time (its plan tree as JSON), compiled to read an
    /// edge. It may read no field a provider sets: the plan holds no column for it.
    fn selector(&self, link: &Link, text: &str) -> Result<Node, String> {
        let tree: NodePlan = serde_json::from_str(text)
            .map_err(|error| format!("a selector that does not parse: {error}"))?;
        let node = Compiler {
            fields: &self.field_names,
            it: self.strings.with(&link.core.it),
            reading: Reading::Edge,
        }
        .node(&tree)?;
        check_columns(
            &self.labels,
            "a selector given at run time",
            &refs_of(&node),
        )?;
        Ok(node)
    }

    /// The edges of `kinds`, kind by kind in graph order, that `selector` does not make false,
    /// each read with its source as both ends.
    pub fn passing(
        &self,
        link: &Link,
        met: &Met,
        kinds: &[String],
        selector: &str,
    ) -> Result<Vec<u32>, String> {
        let cx = self.cx(link, met)?;
        let node = self.selector(cx.link, selector)?;
        let mut out = Vec::new();
        for kind in known_kinds(cx.link, kinds).unwrap_or_default() {
            let ids = cx.link.ids_of_kind(kind);
            out.extend(self.over_candidates(cx, ids, |cx, id, _, kept| {
                let src = cx.src_endpoint(id);
                if selector::evaluate(&node, &Env::new(*cx, Some(id), src, src)) != Truth::False {
                    kept.push(id);
                }
            }));
        }
        Ok(out)
    }
}

impl Rule {
    /// Every selector node the rule reads.
    fn nodes(&self) -> Vec<&Node> {
        match &self.kind {
            RuleKind::Judge(rule) => {
                let mut out: Vec<&Node> = rule.edges.staged.parts.iter().collect();
                out.extend(&rule.unless);
                if let Verdict::Predicates {
                    deny,
                    allow,
                    require,
                } = &rule.verdict
                {
                    out.extend([deny, allow, require].into_iter().flatten());
                }
                out
            }
            RuleKind::Reach(rule) => {
                let mut out: Vec<&Node> = rule.edges.staged.parts.iter().collect();
                out.extend(
                    [&rule.start, &rule.deny, &rule.unless]
                        .into_iter()
                        .flatten(),
                );
                out
            }
            RuleKind::Cycle(rule) => rule.edges.staged.parts.iter().collect(),
            RuleKind::Entities(rule) => rule.nodes(),
            RuleKind::Export(rule) => rule.nodes(),
            RuleKind::Coverage { .. } => Vec::new(),
        }
    }

    fn reads_ordinal(&self) -> bool {
        self.nodes().into_iter().any(|node| node.reads(is_ordinal))
            || self.identity().is_some_and(Identity::reads_ordinal)
    }

    /// The identity of a rule whose rows carry one the evaluator renders.
    fn identity(&self) -> Option<&Identity> {
        match &self.kind {
            RuleKind::Judge(rule) => Some(&rule.identity),
            RuleKind::Reach(rule) => Some(&rule.identity),
            RuleKind::Cycle(rule) => Some(&rule.identity),
            _ => None,
        }
    }

    /// Every ref the rule reads: its selectors, identity columns, group field, covers, an
    /// inventory's field and an export rule's identity.
    fn refs(&self) -> Vec<Ref> {
        let mut out = Vec::new();
        for node in self.nodes() {
            node.refs(&mut out);
        }
        if let Some(identity) = self.identity() {
            out.extend(&identity.fields);
        }
        match &self.kind {
            RuleKind::Judge(_) | RuleKind::Reach(_) => {}
            RuleKind::Cycle(rule) => out.extend([rule.group.0, rule.group.1]),
            RuleKind::Coverage { covers, identity } => {
                for cover in covers {
                    cover.refs(&mut out);
                }
                out.extend(identity);
            }
            RuleKind::Entities(rule) => rule.refs(&mut out),
            RuleKind::Export(rule) => rule.refs(&mut out),
        }
        out
    }
}

fn refs_of(node: &Node) -> Vec<Ref> {
    let mut out = Vec::new();
    node.refs(&mut out);
    out
}

/// The kinds `names` lists that the link has, as interned names, each once, in order. None when
/// it names kinds and the link has none of them, so a reader of them reads no edge; empty when it
/// names none.
fn known_kinds(link: &Link, names: &[String]) -> Option<Vec<Sid>> {
    let mut out: Vec<Sid> = Vec::new();
    for kind in names.iter().filter_map(|name| link.kind_sid(name)) {
        if !out.contains(&kind) {
            out.push(kind);
        }
    }
    (!out.is_empty() || names.is_empty()).then_some(out)
}

/// The edges of `dirty` that a rule over `edges` sees, in `dirty`'s order.
fn dirty_candidates(link: &Link, dirty: &[u32], edges: &Edges) -> Vec<u32> {
    let Some(kinds) = known_kinds(link, &edges.kinds) else {
        return Vec::new();
    };
    dirty
        .iter()
        .copied()
        .filter(|&id| {
            (kinds.is_empty() || kinds.contains(&link.edges.kind_of(id)))
                && link.sees(id, edges.include, edges.exclude)
        })
        .collect()
}

/// The dotted names edge `id` resolves to, joined by commas in target order; None for an edge
/// that resolves to nothing. A target that is a whole module is the module's name.
fn origins_of(cx: &Cx<'_>, id: u32) -> Option<String> {
    let edges = &cx.link.edges;
    if edges.res_of(id) == Res::Unresolved {
        return None;
    }
    let names: Vec<String> = edges
        .targets_of(id)
        .iter()
        .map(|target| {
            if target.s == EMPTY {
                cx.text(target.m).to_string()
            } else {
                format!("{}.{}", cx.text(target.m), cx.text(target.s))
            }
        })
        .collect();
    (!names.is_empty()).then(|| names.join(","))
}

/// What an entrypoint rule sees past what every edge rule sees: `rows` less those of each
/// reference edge whose module has an import edge the rule reports (a row is reported: it is not
/// clean) with the same surface or a dotted prefix of it: a use through an imported module
/// (`module.Name`) is judged at the module's import. Keeps the order of `rows`.
///
/// A use judged at an import hands its offer to the import's rows that have none, the first in
/// row order: `import internal module` and then `module.exported()` bypasses the export of
/// `exported` as much as importing `exported` itself.
fn uses_at_import(link: &Link, rows: Vec<Row>) -> Vec<Row> {
    let (Some(import), Some(reference)) = (link.kind_sid("import"), link.kind_sid("reference"))
    else {
        return rows;
    };
    let edges = &link.edges;
    let reported: FxHashSet<(Sid, Sid)> = rows
        .iter()
        .filter(|row| edges.kind_of(row.edge) == import)
        .map(|row| (link.module_of_edge(row.edge), edges.surface_of(row.edge)))
        .collect();
    let mut kept = Vec::with_capacity(rows.len());
    let mut handed: FxHashMap<(Sid, Sid), String> = FxHashMap::default();
    for row in rows {
        if edges.kind_of(row.edge) != reference {
            kept.push(row);
            continue;
        }
        let Some(surface) = import_judging(link, &reported, row.edge) else {
            kept.push(row);
            continue;
        };
        if let Some(offer) = row.words.offer {
            let key = (link.module_of_edge(row.edge), surface);
            handed.entry(key).or_insert(offer);
        }
    }
    if handed.is_empty() {
        return kept;
    }
    for row in &mut kept {
        if row.words.offer.is_some() || edges.kind_of(row.edge) != import {
            continue;
        }
        let key = (link.module_of_edge(row.edge), edges.surface_of(row.edge));
        row.words.offer = handed.get(&key).cloned();
    }
    kept
}

/// (destination, offer, kept, unresolved) of one row at an edge (`Rules::edge_offers`).
pub type EdgeOffer = (u32, Option<String>, bool, bool);

/// Whether a rule with `offered = wanted` keeps a row: one on its side of the offer, and every row
/// whose end did not resolve, since whether an export offers it is unknown, not no; the rule's
/// `on_unresolved` then judges it.
fn keeps(wanted: bool, row: &Row) -> bool {
    row.judgment == Judgment::Unresolved || row.words.offer.is_some() == wanted
}

/// Whether a reference edge's surface, or a dotted prefix of it, is the surface of a reported
/// import of the edge's module.
pub fn judged_at_import(link: &Link, reported: &FxHashSet<(Sid, Sid)>, id: u32) -> bool {
    import_judging(link, reported, id).is_some()
}

/// The surface of the reported import of the edge's module that a reference edge's surface, or
/// a dotted prefix of it, names; None when there is none.
fn import_judging(link: &Link, reported: &FxHashSet<(Sid, Sid)>, id: u32) -> Option<Sid> {
    let module = link.module_of_edge(id);
    let it = &link.core.it;
    let found = longest_prefix(it.s(link.edges.surface_of(id)), |text| {
        it.get(text)
            .filter(|&surface| reported.contains(&(module, surface)))
    });
    found.map(|(_, surface)| surface)
}

/// `rows`, grouped by edge in id order (`edges` lists each edge once), with the edges put in
/// `order` (positions into `edges`); an edge's rows keep their order.
fn in_order<T>(rows: Vec<T>, edges: &[u32], order: &[u32], edge_of: impl Fn(&T) -> u32) -> Vec<T> {
    let mut starts = Vec::with_capacity(edges.len() + 1);
    let mut at = 0;
    for &edge in edges {
        starts.push(at);
        while at < rows.len() && edge_of(&rows[at]) == edge {
            at += 1;
        }
    }
    starts.push(rows.len());
    let mut slots: Vec<Option<T>> = rows.into_iter().map(Some).collect();
    let mut out = Vec::with_capacity(slots.len());
    for &position in order {
        let position = position as usize;
        for slot in &mut slots[starts[position]..starts[position + 1]] {
            out.extend(slot.take());
        }
    }
    out
}

fn is_ordinal(field: Ref) -> bool {
    field == Ref::Edge(EdgeField::Ordinal)
}

fn evaluate_ref<'a>(field: Ref, env: &Env<'a>) -> Value<'a> {
    selector::Resolve::resolve(env, field)
}

/// The judgment of one destination of a judged rule: its selection, a signature rule's unknown
/// type, its verdict and `unless`. `deny`, `allow` and `require` are all judged, so each one's
/// reads are made.
pub(crate) fn decide<'a>(rule: &'a Judged, env: &Env<'a>) -> Judgment {
    let unknown_type = || match (&rule.signature, env.edge) {
        (Some(signature), Some(id)) => signature.unknown_type(&env.cx, id, &env.dst),
        _ => false,
    };
    let verdict = || match &rule.verdict {
        Verdict::Inventory => Truth::True,
        Verdict::DefaultAllow => truth(&EXPORTED, env).negate(),
        Verdict::UseShape(use_shape) => use_shape.violation(env),
        Verdict::Predicates {
            deny,
            allow,
            require,
        } => {
            let mut parts = Vec::with_capacity(3);
            if let Some(deny) = deny {
                parts.push(truth(deny, env));
            }
            if let Some(allow) = allow {
                parts.push(truth(allow, env).negate());
            }
            if let Some(require) = require {
                parts.push(truth(require, env).negate());
            }
            if parts.is_empty() {
                Truth::True
            } else {
                any_of(parts)
            }
        }
    };
    let unless = || rule.unless.as_ref().map(|unless| truth(unless, env));
    judgment(
        rule.edges.staged.truth(env),
        env.dst.unresolved,
        unknown_type,
        verdict,
        unless,
    )
}

/// The judgment of one destination from what a rule reads of it; `tests/rules/judgment.txt`
/// holds it. An input after `unresolved` is read only where the judgment depends on it: a label
/// set two ways is met only where a judgment reads it.
pub fn judgment(
    selected: Truth,
    unresolved: bool,
    unknown_type: impl FnOnce() -> bool,
    verdict: impl FnOnce() -> Truth,
    unless: impl FnOnce() -> Option<Truth>,
) -> Judgment {
    if selected == Truth::False {
        return Judgment::Clean;
    }
    if !unresolved && unknown_type() {
        return Judgment::UnknownType;
    }
    if unresolved {
        return Judgment::Unresolved;
    }
    if selected == Truth::Unknown {
        return Judgment::UnknownSelection;
    }
    let verdict = verdict();
    if verdict == Truth::False {
        return Judgment::Clean;
    }
    if unless() == Some(Truth::True) {
        return Judgment::Clean;
    }
    if verdict == Truth::Unknown {
        Judgment::UnknownViolation
    } else {
        Judgment::Violation
    }
}

/// Each edge's place among the edges with the same module, scope, kind and surface, in graph
/// order (`GraphIndex.ordinals`); an edge a producer repeats takes its last row's place.
fn ordinals(link: &Link, repeats: &[(u32, u32)]) -> Vec<u32> {
    let edges = &link.edges;
    let mut counters: FxHashMap<(Sid, Sid, Sid, Sid), u32> = FxHashMap::default();
    let mut out = Vec::with_capacity(edges.len());
    for id in 0..edges.len() as u32 {
        let (module, scope) = link.site_of(id);
        let counter = counters
            .entry((module, scope, edges.kind_of(id), edges.surface_of(id)))
            .or_insert(0);
        out.push(*counter);
        *counter += 1;
    }
    for &(row, last) in repeats {
        if let (Some(&place), true) = (out.get(last as usize), (row as usize) < out.len()) {
            out[row as usize] = place;
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::{Judgment, judgment};
    use crate::link::rules::value::Truth;
    use std::cell::Cell;

    /// The table of `judgment` (`tests/rules/judgment.txt`).
    const JUDGMENT: &str = include_str!("../../../tests/rules/judgment.txt");

    fn truth(name: &str) -> Truth {
        match name {
            "true" => Truth::True,
            "false" => Truth::False,
            "unknown" => Truth::Unknown,
            other => panic!("not a truth: {other}"),
        }
    }

    fn judgment_named(name: &str) -> Judgment {
        Judgment::named(name).unwrap()
    }

    #[test]
    fn a_judgment_follows_its_table_and_reads_only_the_inputs_it_needs() {
        let mut rows = 0;
        for line in JUDGMENT.lines() {
            if line.trim().is_empty() || line.starts_with('#') {
                continue;
            }
            let [
                selected,
                unresolved,
                unknown_type,
                verdict,
                unless,
                expected,
            ] = line.split_whitespace().collect::<Vec<_>>()[..]
            else {
                panic!("a row needs six columns: {line}");
            };
            // An input the row marks `-` must not be read: `read` names each one that was.
            let read: Cell<Vec<&str>> = Cell::new(Vec::new());
            let note = |name: &'static str| {
                let mut seen = read.take();
                seen.push(name);
                read.set(seen);
            };
            let found = judgment(
                truth(selected),
                unresolved == "yes",
                || {
                    note("unknown_type");
                    unknown_type == "yes"
                },
                || {
                    note("verdict");
                    truth(verdict)
                },
                || {
                    note("unless");
                    (unless != "none").then(|| truth(unless))
                },
            );
            assert_eq!(found, judgment_named(expected), "{line}");
            let read = read.take();
            for (name, column) in [
                ("unknown_type", unknown_type),
                ("verdict", verdict),
                ("unless", unless),
            ] {
                assert_eq!(read.contains(&name), column != "-", "{name} read: {line}");
            }
            rows += 1;
        }
        assert_eq!(rows, 16, "the table has {rows} rows");
    }

    /// The plan of an empty config over an empty snapshot.
    const EMPTY_PLAN: &str = r#"{"module_count": 0, "group": null, "modules": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855", "fields": [], "assigns": [], "zones": {"within": [], "default": "internal", "default_sources": [], "zones": [{"name": "internal", "parent": "", "paths": [], "override": false, "source": "zones.internal"}]}, "registries": [], "exports": [], "shapes": [], "core_bases": {"abc": [], "abc_metas": [], "enum": [], "protocol": [], "exception": []}, "kinds": [], "provided": [], "failed": [], "rules": [], "levels": [], "repeats": []}"#;

    /// An empty snapshot's link.
    fn empty_link() -> crate::link::Link {
        let mut it = crate::link::intern::Interner::new();
        let facts = crate::link::facts::decode_lines(&mut it, Vec::new()).expect("no records");
        crate::link::Link::build(&crate::link::LinkConfig::default(), it, facts)
            .expect("an empty link")
    }

    /// An empty snapshot's link, frozen.
    fn frozen_link() -> crate::link::Link {
        let mut link = empty_link();
        link.freeze();
        link
    }

    #[test]
    fn rules_read_only_the_link_they_were_made_over() {
        let mut first = frozen_link();
        let second = frozen_link();
        assert_ne!(first.freeze_id(), second.freeze_id());
        let rules = super::Rules::new(&first, EMPTY_PLAN, 1).expect("an empty plan");
        assert!(rules.conflicts(&first).is_ok());
        assert_eq!(
            rules.conflicts(&second).err().as_deref(),
            Some("these rules were made over another link than the one they read")
        );
        assert_eq!(first.freeze(), first.freeze_id().unwrap_or_default());
        assert!(rules.conflicts(&first).is_ok());
    }

    #[test]
    fn rules_refuse_a_link_that_grew_after_they_were_made() {
        let mut link = frozen_link();
        let rules = super::Rules::new(&link, EMPTY_PLAN, 1).expect("an empty plan");
        link.core
            .it
            .intern("a name interned after the rules were made");
        assert_eq!(
            rules.conflicts(&link).err().as_deref(),
            Some("the link the rules read grew after the rules were made")
        );
    }

    #[test]
    fn a_frozen_link_refuses_pack_edges_and_keeps_its_indexes() {
        let mut link = frozen_link();
        let pack = link.core.it.get("").expect("the empty string");
        assert_eq!(
            link.add_pack(Vec::new(), pack, &[]).err().as_deref(),
            Some("the link is frozen for the rules; an edge came after the last pack output")
        );
        let rules = super::Rules::new(&link, EMPTY_PLAN, 1).expect("an empty plan");
        assert!(rules.conflicts(&link).is_ok());
    }

    #[test]
    fn rules_refuse_a_link_that_is_not_frozen() {
        assert_eq!(
            super::Rules::new(&empty_link(), EMPTY_PLAN, 1)
                .err()
                .as_deref(),
            Some("rules read a frozen link: freeze it first")
        );
    }
}
