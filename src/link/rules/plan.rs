//! The plan Python hands the evaluator (hoglint/native/plan.py): the config as data. Nothing in
//! it is computed per module or per symbol, except the columns of fields a Python provider sets.
//! A key the plan's types do not read is an error (`deny_unknown_fields`): a key Python spells
//! another way would otherwise read as its default.

use super::labels::Labels;
use super::selector::Ref;
use serde::Deserialize;
use std::collections::BTreeMap;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Plan {
    /// `len(graph.modules)`: the evaluator finds the same modules in the link.
    pub module_count: usize,
    /// The sha256, in hex, of `graph.modules` joined by newlines: provider columns hold one
    /// label per module in this order.
    pub modules: String,
    pub fields: Vec<FieldPlan>,
    pub assigns: Vec<AssignPlan>,
    pub zones: ZonesPlan,
    pub registries: Vec<RegistryPlan>,
    pub exports: Vec<ExportPlan>,
    pub shapes: Vec<ShapePlan>,
    pub core_bases: CoreBasesPlan,
    pub kinds: Vec<KindPlan>,
    /// Per provider-set field, what its provider gives each module, when a rule or a domain reads
    /// any provider-set field (D54); else empty.
    pub provided: Vec<ProvidedPlan>,
    /// Fields whose provider failed: outside the graph's modules they read as unknown.
    pub failed: Vec<String>,
    pub rules: Vec<RulePlan>,
    pub levels: Vec<LevelPlan>,
    /// (row, last row) of each edge a producer repeats: it takes its last row's ordinal.
    pub repeats: Vec<(u32, u32)>,
    /// The field of `[roles] group`, a module's package: an export offers only objects of its
    /// own module's package (`offers.rs`). None: of its own `within` root.
    pub group: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FieldPlan {
    pub name: String,
    /// string, id, enum, set, bool, zone, ordered or int.
    #[serde(rename = "type")]
    pub kind: String,
    pub on_symbol: bool,
    pub provided: bool,
    pub domain: Option<DomainPlan>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DomainPlan {
    pub everywhere: bool,
    pub globs: Vec<String>,
    pub selector: Option<NodePlan>,
}

/// A value an assignment sets: a string (maybe a `{name}` template) or a bool, with the text a
/// conflict compares (`repr`) for anything else.
#[derive(Deserialize, Clone)]
#[serde(rename_all = "lowercase")]
pub enum SetValue {
    Text(String),
    Bool(bool),
    /// A list, for a set field: its items, strings by the schema.
    Items(Vec<String>),
    /// Any other value: its `str()` and its `repr()`.
    Other(String, String),
}

#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SymbolMatchPlan {
    pub decorated_by: Vec<String>,
    pub subclass_of: Vec<String>,
    /// The symbols' full dotted names.
    pub names: Vec<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AssignPlan {
    #[serde(rename = "match")]
    pub matches: Vec<String>,
    pub except_paths: Vec<String>,
    pub except_values: Vec<(String, Vec<String>)>,
    pub only_values: Vec<(String, Vec<String>)>,
    pub sets: Vec<(String, SetValue)>,
    #[serde(rename = "override")]
    pub overrides: bool,
    pub symbols: Option<SymbolMatchPlan>,
    /// The config entry as `explain` and a conflict name it (`Assignment.label`).
    pub source: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ZonePlan {
    pub name: String,
    pub parent: String,
    pub paths: Vec<String>,
    #[serde(rename = "override")]
    pub overrides: bool,
    /// The zone's entry as `explain` names it.
    pub source: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ZonesPlan {
    pub within: Vec<String>,
    pub default: String,
    /// Per `within`, how `explain` names the default zone under it.
    pub default_sources: Vec<String>,
    pub zones: Vec<ZonePlan>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RegistryPlan {
    pub name: String,
    pub module: String,
    pub loader: String,
    pub attribute: String,
    pub lifecycle: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ExportPlan {
    pub name: String,
    /// The export's `[shapes]` policy, by place.
    pub shape: usize,
    pub within: String,
    pub paths: Vec<String>,
    pub subclass_of: Vec<String>,
    /// Only these symbols are members, not their subclasses (`ExportSpec.symbols`).
    pub symbols: Vec<String>,
    pub audience: Option<NodePlan>,
}

/// A `[shapes]` policy (`ShapePolicy`).
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ShapePlan {
    pub name: String,
    pub data: Vec<String>,
    pub allow: Vec<String>,
    pub deny: Vec<String>,
    /// The shape that makes a behavior class where `owned_elsewhere` holds for a class of it in
    /// the lineage.
    pub behavior: Option<String>,
    /// `unknown = "incomplete"`.
    pub incomplete: bool,
    /// `signatures = true`: the signatures of what the export hands out are part of it.
    pub signatures: bool,
    /// An entity selector: a symbol it holds for is allowed as it stands.
    pub allow_symbols: Option<NodePlan>,
    /// An entity selector: a class it holds for is its owner's contract, so an allowed class that
    /// is no data shape is walked only where it does not hold.
    pub owned_elsewhere: Option<NodePlan>,
    /// The types a slot's row reads as unknown when an export rule walks under the policy.
    pub unknown_types: Vec<String>,
}

/// The base classes and metaclasses that make each core shape (`exports.core_shape_bases`): the
/// Python lists are the only copy. Any other key is a shape, so no key is unknown.
#[derive(Deserialize)]
pub struct CoreBasesPlan {
    pub abc_metas: Vec<String>,
    /// Each shape a class has when its lineage holds one of the shape's bases
    /// (`exports.SHAPE_BASES`).
    #[serde(flatten)]
    pub bases: BTreeMap<String, Vec<String>>,
}

/// What an export rule checks (`ExportPrimitive`).
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ExportRulePlan {
    /// The exports it checks, by place, in order.
    pub exports: Vec<usize>,
    /// The contexts it reads, and the ones it leaves out: type-only and test unless the rule
    /// names its own.
    pub include: u8,
    pub exclude: u8,
    pub on_unknown: String,
    pub on_unresolved: String,
    /// Its `from`: which export modules it judges, read of the module alone.
    pub start: Option<NodePlan>,
    /// Where each signature rule of `slots_reported_by` reads a member's rows (None: in every
    /// module); there only a class's shape is judged. Empty: every slot is judged in full.
    pub slot_owners: Vec<Option<NodePlan>>,
    /// The slot policy of each signature rule of `slots_reported_by`, in the same order.
    pub slot_policies: Vec<SlotPolicyPlan>,
}

/// The parts of a signature rule's selection that do not read only the source, joined (None
/// when there are none), and the endpoint it reads a row's destination by.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SlotPolicyPlan {
    pub rest: Option<NodePlan>,
    pub endpoint: String,
    /// The contexts the rule reads, and the ones it leaves out.
    pub include: u8,
    pub exclude: u8,
}

/// One thing a coverage rule needs covered (`CoverSpec`).
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CoverPlan {
    /// The rule whose column it reads, or None for an edge or entity selection.
    pub rule: Option<String>,
    /// That column as a ref path.
    pub column: Vec<String>,
    /// The kinds an edge selection pins, sorted; None when it pins none.
    pub kinds: Option<Vec<String>>,
    /// Its conjuncts that read only an edge's kind and contexts, joined, and the others; every
    /// conjunct of an entity selection is in `rest`.
    pub by_edge: Option<NodePlan>,
    pub rest: Vec<NodePlan>,
    /// src, dst, surface, chain or items for an edge selection, module, location or registered
    /// for an entity selection.
    pub endpoint: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct KindPlan {
    pub name: String,
    pub subclass_of: Vec<String>,
    pub decorated_by: Vec<String>,
    pub abstract_: Option<bool>,
    pub decl: String,
}

/// A label value, for a provider column: `none` where the provider sets nothing.
#[derive(Deserialize, Clone)]
#[serde(rename_all = "lowercase")]
pub enum ValuePlan {
    None,
    Text(String),
    Bool(bool),
    Set(Vec<String>),
    Zone(String),
}

/// What a Python provider gives one path for one field: the value, the text a conflict names it
/// by (`repr`), and the provider as `explain` names it.
#[derive(Deserialize, Clone)]
#[serde(deny_unknown_fields)]
pub struct ProviderValuePlan {
    pub value: SetValue,
    pub repr: String,
    pub source: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ProvidedPlan {
    pub field: String,
    /// What the provider gives each module, in graph order; None where it gives nothing.
    pub values: Vec<Option<ProviderValuePlan>>,
}

/// What the labels of paths read, with no link: owners at report time (`labels::PathLabels`).
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct LabelPlan {
    pub fields: Vec<FieldPlan>,
    pub assigns: Vec<AssignPlan>,
    pub zones: ZonesPlan,
}

impl LabelPlan {
    pub fn parse(text: &str) -> Result<LabelPlan, String> {
        serde_json::from_str(text)
            .map_err(|error| format!("a label plan that does not parse: {error}"))
    }
}

/// A level (`LevelSpec`): the field it groups by and its `select`, both entity reads.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct LevelPlan {
    pub group_by: String,
    pub select: Option<NodePlan>,
}

/// One rule of the plan: its id, and its mode with what that mode reads. serde cannot refuse
/// unknown keys next to `flatten`; the struct of the mode refuses every key it does not read.
#[derive(Deserialize)]
pub struct RulePlan {
    pub id: String,
    #[serde(flatten)]
    pub mode: ModePlan,
    /// A rule over edges: its selectors by config key, as `explain edge:` names them. Entity,
    /// coverage and export rules select no edges and leave it out.
    #[serde(default)]
    pub selectors: Vec<(String, NodePlan)>,
}

/// How the evaluator treats a rule, as the rule's Python class states it (`RuleType.NATIVE_MODE`).
#[derive(Deserialize)]
#[serde(tag = "mode", rename_all = "lowercase")]
pub enum ModePlan {
    /// `decide` per destination, findings as rows (edge, entrypoint, signature, use-shape and
    /// edge inventory rules).
    Judge(JudgePlan),
    /// The search of a reach rule.
    Reach(ReachPlan),
    /// The group pairs of a cycle rule.
    Cycle(CyclePlan),
    /// The whole check of an export rule.
    Export(ExportModePlan),
    /// The paths a coverage rule needs covered.
    Coverage(CoveragePlan),
    /// A layout rule's or an entity inventory's entities.
    Entities(EntitiesRulePlan),
}

/// Which edges a rule over edges sees and how it selects them.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct EdgesPlan {
    /// The kinds in the order the rule reads them; every kind when empty.
    pub kinds: Vec<String>,
    pub include: u8,
    pub exclude: u8,
    /// origin, surface or via.
    pub endpoint: String,
    /// The conjuncts of `from` and `select` (of `select` alone for a reach rule), in order.
    pub selection: Vec<NodePlan>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct JudgePlan {
    pub edges: EdgesPlan,
    pub identity: Vec<Vec<String>>,
    pub unless: Option<NodePlan>,
    /// A signature rule: it sees public callables only, once per slot, and judges a slot with no
    /// usable type apart (`SignaturePrimitive`).
    pub signature: Option<SignaturePlan>,
    pub verdict: VerdictPlan,
    /// The judgments whose rows Python words as findings, by name: only their rows carry the
    /// identity, so an identity column is read where a finding needs it.
    pub identified: Vec<String>,
    /// The refs a message names where the judgment reads them unknown.
    pub unknown_refs: UnknownRefsPlan,
    /// An entrypoint rule that judges a later use of an imported name at its import.
    pub uses_at_import: bool,
    /// Which rows the rule keeps by their offer (`offers.rs`): with `Some(true)` only the rows
    /// an export offers, with `Some(false)` only those no export offers; each row then names its
    /// offer. None: every row, and no offers.
    pub offered: Option<bool>,
    /// Whether each row names its origin, the objects its edge resolves to (`Words.origin`).
    pub origins: bool,
}

/// Per selector, the paths of the refs it reads, each once, in its order.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct UnknownRefsPlan {
    /// `from`, then `select`.
    pub selection: Vec<Vec<Vec<String>>>,
    /// `deny`, `allow`, `require`.
    pub verdict: Vec<Vec<Vec<String>>>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SignaturePlan {
    /// The destination symbols it reads as of unknown type.
    pub unknown_types: Vec<String>,
}

/// How a judged rule decides a selected destination.
#[expect(
    clippy::large_enum_variant,
    reason = "decoded once per rule, so its size costs nothing"
)]
#[derive(Deserialize)]
#[serde(tag = "kind", rename_all = "kebab-case", deny_unknown_fields)]
pub enum VerdictPlan {
    /// `deny`, `allow` and `require`, all judged; with none, the selection is the finding.
    Predicates {
        deny: Option<NodePlan>,
        allow: Option<NodePlan>,
        require: Option<NodePlan>,
    },
    /// An entrypoint rule with no predicate: a violation is a destination it does not export.
    DefaultAllow,
    /// A use-shape rule's shapes (`UseShapePrimitive`).
    UseShape(UseShapePlan),
    /// An inventory over edges (`classify`): every selected destination is a row, the first with
    /// each identity only.
    Inventory,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReachPlan {
    pub edges: EdgesPlan,
    pub identity: Vec<Vec<String>>,
    /// The judgments whose rows Python words as findings (`JudgePlan::identified`).
    pub identified: Vec<String>,
    /// Its `from`: which modules it searches from, read of the module alone.
    pub start: Option<NodePlan>,
    pub deny: Option<NodePlan>,
    pub unless: Option<NodePlan>,
    /// The search goes on through a denied target (`through_denied`).
    pub through_denied: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CyclePlan {
    pub edges: EdgesPlan,
    pub identity: Vec<Vec<String>>,
    /// The judgments whose rows Python words as findings (`JudgePlan::identified`).
    pub identified: Vec<String>,
    /// The field whose values are the nodes of its graph (`CyclePrimitive.group_field`).
    pub group: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ExportModePlan {
    pub identity: Vec<Vec<String>>,
    pub export: ExportRulePlan,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CoveragePlan {
    pub covers: Vec<CoverPlan>,
}

/// A layout rule or an entity inventory: its selection and `require` are entity selectors.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct EntitiesRulePlan {
    pub selection: Vec<NodePlan>,
    pub require: Option<NodePlan>,
    pub identity: Vec<Vec<String>>,
    pub entities: EntitiesPlan,
}

/// A rule over entities (`EntityRule`).
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct EntitiesPlan {
    pub on_symbol: bool,
    /// The kinds a `select` pins, sorted; None when it pins none.
    pub wanted: Option<Vec<String>>,
    /// An inventory's `exactly_one` field.
    pub exactly_one: Option<String>,
}

/// A use-shape rule's shapes (`UseShapePrimitive`).
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct UseShapePlan {
    pub allow: Vec<String>,
    pub deny: Vec<String>,
    /// `flow = "def-use"`: the edge's `flow_shape` attr replaces its shape.
    pub flow: bool,
}

#[derive(Deserialize, Clone)]
#[serde(rename_all = "lowercase")]
pub enum NodePlan {
    And(Vec<NodePlan>),
    Or(Vec<NodePlan>),
    Not(Box<NodePlan>),
    Bare(OperandPlan),
    Cmp(String, OperandPlan, OperandPlan),
}

#[derive(Deserialize, Clone)]
#[serde(rename_all = "lowercase")]
pub enum OperandPlan {
    Ref(Vec<String>),
    /// `none` (None), `true`/`false`, or a string or number as `str()` writes it.
    Lit(Option<LiteralPlan>),
    /// A list literal's items as `str()` writes them.
    List(Vec<String>),
}

#[derive(Deserialize, Clone)]
#[serde(untagged)]
pub enum LiteralPlan {
    Bool(bool),
    Text(String),
}

impl Plan {
    /// The plan is for the link's graph: its modules, `names` in the link's order, are the ones
    /// the plan's columns list, in that order.
    pub fn check_modules(&self, names: &[&str]) -> Result<(), String> {
        if names.len() != self.module_count {
            return Err(format!(
                "the link holds {} graph modules, the graph {}",
                names.len(),
                self.module_count
            ));
        }
        if crate::sha256_hex(names.join("\n").as_bytes()) != self.modules {
            return Err(
                "the rule plan lists the graph's modules in another order than the link".into(),
            );
        }
        Ok(())
    }

    pub fn parse(text: &str) -> Result<Plan, String> {
        serde_json::from_str(text)
            .map_err(|error| format!("a rule plan that does not parse: {error}"))
    }
}

/// D43: a reader of a module field a Python provider sets needs that field's column in the
/// plan. Without it the evaluator would read no label at all, a clean answer nothing checks.
pub(crate) fn check_columns(labels: &Labels, reader: &str, refs: &[Ref]) -> Result<(), String> {
    for field in refs.iter().filter_map(|field| field.field()) {
        let spec = &labels.fields[field];
        if spec.provided && !spec.on_symbol && !labels.columns[field] {
            return Err(format!(
                "{reader} reads field {}, which a provider sets, but the rule plan holds no \
                 column for it",
                spec.name
            ));
        }
    }
    Ok(())
}
