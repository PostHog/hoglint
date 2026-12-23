//! The native link: schema-v3 facts in, modules, resolution, class ancestry and the core edges
//! out, with the semantics of hoglint/core. A pure core: no files, no clock, no globals. The
//! Python binding (`hoglint-native`) and the `hoglint-link` debug binary are its shells.
//!
//! These sources live below `src/`, so the extractor build id (top-level `src/*.rs`) and the
//! fact cache keyed on it stay valid when only the link changes.

pub mod address;
pub mod answer;
pub mod demand;
pub mod facts;
pub mod index;
pub mod instance;
pub mod intern;
pub mod packed;
pub mod packs;
pub mod paths;
pub mod produce;
pub mod queries;
pub mod resolve;
pub mod rules;
pub mod scope;
pub mod store;
pub mod surface;
pub mod trace;
pub mod used;

/// Estimated heap bytes of a link's parts, for memory reports (`Link.heap()` in the binding).
/// The estimate counts allocated capacity and hash table buckets; allocator overhead and
/// fragmentation are not in it, so it stays below the process RSS.
pub mod heap {
    use super::facts::{Argument, FileFacts, V};
    use rustc_hash::{FxHashMap, FxHashSet};
    use std::mem::size_of;

    pub fn vec<T>(items: &Vec<T>) -> usize {
        items.capacity() * size_of::<T>()
    }

    pub fn text(s: &str) -> usize {
        s.len()
    }

    /// Buckets of a hash table that holds `capacity` items at hashbrown's 7/8 load factor.
    fn buckets(capacity: usize) -> usize {
        if capacity == 0 {
            return 0;
        }
        (capacity * 8 / 7).next_power_of_two()
    }

    pub fn map<K, T>(table: &FxHashMap<K, T>) -> usize {
        buckets(table.capacity()) * (size_of::<(K, T)>() + 1)
    }

    pub fn set<K>(table: &FxHashSet<K>) -> usize {
        buckets(table.capacity()) * (size_of::<K>() + 1)
    }

    pub fn value(v: &V) -> usize {
        match v {
            V::Null | V::Chain(_) | V::Opaque(_) | V::Scalar | V::Other => 0,
            V::Str(_, parsed) => parsed.as_ref().map_or(0, |p| size_of::<V>() + value(p)),
            V::Call(inner, _, sole) => {
                size_of::<V>() + value(inner) + sole.as_deref().map_or(0, value)
            }
            V::Attr(inner, _) | V::Star(inner) | V::Unary(inner) => size_of::<V>() + value(inner),
            V::Compare(first, rest) => size_of::<V>() + value(first) + values(rest),
            V::Sub(a, b) | V::Bin(_, a, b) => 2 * size_of::<V>() + value(a) + value(b),
            V::Tuple(items) | V::List(items) | V::Set(items) | V::BoolOp(items) => values(items),
            V::Dict(pairs) => {
                let mut out = vec(pairs);
                for (key, val) in pairs {
                    out += key.as_ref().map_or(0, value) + value(val);
                }
                out
            }
        }
    }

    fn values(items: &Vec<V>) -> usize {
        vec(items) + items.iter().map(value).sum::<usize>()
    }

    /// The kinds `record` splits a record's heap into.
    pub const KINDS: [&str; 10] = [
        "facts.imports",
        "facts.defs",
        "facts.assigns",
        "facts.refs",
        "facts.strs",
        "facts.calls",
        "facts.uses",
        "facts.counts",
        "facts.tags",
        "facts.keys",
    ];

    /// Heap bytes of one record per kind (`KINDS`), its rows, values and text together.
    pub fn record(f: &FileFacts) -> [usize; 10] {
        let mut defs = vec(&f.defs);
        for d in &f.defs {
            defs += values(&d.bases) + values(&d.dec) + vec(&d.params);
            defs += d
                .params
                .iter()
                .map(|p| p.annotation.as_ref().map_or(0, value))
                .sum::<usize>();
            defs += d.ret.as_ref().map_or(0, value);
        }
        let mut assigns = vec(&f.assigns);
        for a in &f.assigns {
            assigns += values(&a.targets);
            assigns += a.value.as_ref().map_or(0, value) + a.ann.as_ref().map_or(0, value);
        }
        let refs = vec(&f.refs)
            + f.refs
                .iter()
                .map(|r| text(&r.chain) + text(&r.up))
                .sum::<usize>();
        let mut strs = vec(&f.strs);
        for r in &f.strs {
            strs += r.value.as_deref().map_or(0, text) + text(&r.up);
            if let Some(parts) = &r.parts {
                strs += vec(parts);
                strs += parts
                    .iter()
                    .map(|p| p.as_deref().map_or(0, text))
                    .sum::<usize>();
            }
        }
        let mut calls = vec(&f.calls);
        for c in &f.calls {
            calls += text(&c.callee);
            calls += match &c.argument {
                Argument::Literal(s) | Argument::Name(s) | Argument::Opaque(s) => text(s),
                Argument::Missing | Argument::Expr => 0,
            };
            calls += c.head.as_deref().map_or(0, text);
        }
        let mut keys = vec(&f.keys) + text(&f.path) + text(&f.status) + text(&f.error);
        keys += f.keys.iter().map(|(k, _)| text(k)).sum::<usize>();
        [
            vec(&f.imports),
            defs,
            assigns,
            refs,
            strs,
            calls,
            vec(&f.uses),
            vec(&f.callees) + vec(&f.names),
            vec(&f.tags),
            keys,
        ]
    }
}

use facts::FactSet;
use index::EdgeIndex;
use intern::{Interner, Sid};
use paths::{ModuleIndex, ModuleNamer, PathGlobs};
use produce::{
    EdgeStore, FileTouches, KIND_NAMES, LimitSite, NO_FILE, PackRow, PackRun, Producers, Producing,
    RegistryCall, Sequences, Symbols,
};
use rayon::prelude::*;
use resolve::Core;
use rules::glob::ExportPaths;
use rustc_hash::{FxHashMap, FxHashSet};
use scope::{CONTEXT_NAMES, Scope, ctx};
use serde::Deserialize;
use serde_json::{Value as J, json};
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Instant;

/// What the link needs to know about a repo (hoglint/core/config.py `CoreConfig`), plus the
/// inputs Python computes: the analyzed files, site-packages paths and builtin names.
#[derive(Debug, Clone, Deserialize, Default)]
pub struct LinkConfig {
    pub source_roots: Vec<String>,
    #[serde(default)]
    pub first_party: Vec<String>,
    #[serde(default)]
    pub test_paths: Vec<String>,
    #[serde(default)]
    pub migration_paths: Vec<String>,
    #[serde(default)]
    pub dynamic_loaders: Vec<String>,
    #[serde(default)]
    pub dataclass_decorators: Vec<String>,
    /// Those of `dataclass_decorators` that always make a frozen dataclass.
    #[serde(default)]
    pub frozen_dataclass_decorators: Vec<String>,
    /// Limit 12: the decorators that register a decorated item as itself, outermost.
    #[serde(default)]
    pub registering_decorators: Vec<String>,
    /// Limit 12: the decorators trusted under a registering one; `name()` for a factory a call
    /// of which is the decorator.
    #[serde(default)]
    pub wrapper_decorators: Vec<String>,
    /// Base classes whose subclasses' annotated class attributes are `__init__` fields too.
    #[serde(default)]
    pub dataclass_bases: Vec<String>,
    #[serde(default)]
    pub patch_callees: Vec<String>,
    /// The full names of the patch callees an import alias may call (`unittest.mock.patch`).
    #[serde(default)]
    pub patch_aliases: Vec<String>,
    /// Callees whose first argument is a dotted path: by last name, or by last dotted parts.
    #[serde(default)]
    pub path_callees: Vec<String>,
    /// Modules (dotted names or `*` globs) whose strings are paths wherever they stand, such as
    /// settings modules: packs declare them.
    #[serde(default)]
    pub path_modules: Vec<String>,
    /// Full dotted names whose every use makes a reference edge (`[discovery] reference_names`).
    #[serde(default)]
    pub reference_names: Vec<String>,
    /// The files of exports whose signatures are part of their contract.
    #[serde(default)]
    pub contract_surfaces: Vec<SurfaceConfig>,
    /// The files of every export.
    #[serde(default)]
    pub export_surfaces: Vec<SurfaceConfig>,
    /// Each `[registries]` entry's file and attribute: the link reads what the attribute's value
    /// registers (`Producers::sequences`).
    #[serde(default)]
    pub registries: Vec<RegistryConfig>,
    /// Python's `dir(builtins)` of the interpreter that runs the packs.
    #[serde(default)]
    pub builtins: Vec<String>,
    /// Third-party file -> its path inside its site-packages root.
    #[serde(default)]
    pub external: Vec<(String, String)>,
    /// Files that produce edges, in order. Every other record only resolves.
    pub analyzed: Vec<String>,
    /// Record what each analyzed file's edges read from other files, and every repo file's
    /// interface (`trace`). Off in a normal check.
    #[serde(default)]
    pub trace: bool,
    /// Keep each analyzed file's work for observation (`answer::FileWork`): its writes,
    /// edges, reads and cross-file writes. Recording without the trace dump's interfaces.
    #[serde(default)]
    pub record: bool,
}

/// One registry: the files a loader imports by path (`module`, a glob) and the attribute it
/// reads there.
#[derive(Debug, Clone, Deserialize, Default)]
pub struct RegistryConfig {
    pub module: String,
    pub attribute: String,
    /// The callable that loads the files (`app.registry.load_modules`).
    #[serde(default)]
    pub loader: String,
}

/// One contract surface: an export's `within` and `paths` (hoglint/globs.py `ExportPaths`).
#[derive(Debug, Clone, Deserialize, Default)]
pub struct SurfaceConfig {
    pub within: String,
    pub paths: Vec<String>,
}

impl LinkConfig {
    pub fn from_json(text: &str) -> Result<LinkConfig, serde_json::Error> {
        serde_json::from_str(text)
    }
}

/// Seconds per link stage.
#[derive(Debug, Default, Clone)]
pub struct Timings {
    pub stages: Vec<(&'static str, f64)>,
}

impl Timings {
    fn mark(&mut self, name: &'static str, started: Instant) -> Instant {
        self.stages.push((name, started.elapsed().as_secs_f64()));
        Instant::now()
    }
}

/// One inherit or decorate fact for `SymbolFacts`: (owner symbol, surface, names, frozen,
/// called, resolved, classes).
pub type ClassFact = (String, String, Vec<String>, bool, bool, bool, String);

/// A pack edge to add (`Link::add_pack`), its strings interned and its record found.
pub struct NewPackRow {
    pub kind: Sid,
    pub producer: Sid,
    pub path: Sid,
    pub file: u32,
    pub module: Sid,
    pub scope: Sid,
    pub line: u32,
    pub col: u32,
    pub surface: Sid,
    pub targets: Vec<resolve::Ent>,
    pub res: scope::Res,
    pub ctx: u8,
    pub via: Vec<resolve::Ent>,
    pub use_: Sid,
    pub shape: Sid,
    pub shape_detail: Sid,
    pub attrs: Vec<(Sid, Sid)>,
}

/// The next id `Link::freeze` gives.
static NEXT_FREEZE: AtomicU64 = AtomicU64::new(1);

/// Positions are stable across content edits. Module names, package
/// precedence, test contexts and scan roots depend on the listing and
/// configuration. Current status and the scope objects do not.
#[derive(serde::Serialize, Deserialize)]
pub struct Layout {
    files: String,
    contexts: Vec<u8>,
    chosen: Vec<u32>,
    stubs: Vec<u32>,
    dirs: Vec<String>,
    heads: Vec<String>,
    pub scopes: Vec<u32>,
    pub winners: Vec<u32>,
    pub names: Vec<u32>,
    pub duplicates: Vec<Vec<u32>>,
    pub tests: Vec<u32>,
}
fn inventory(files: &FactSet) -> String {
    let mut data = Vec::with_capacity(files.files.len() * 64);
    for f in &files.files {
        data.extend_from_slice(f.path.as_bytes());
        data.push(0);
    }
    crate::sha256_hex(&data)
}

impl Layout {
    fn from_link(l: &Link) -> Self {
        let idx = &l.core.index;
        let it = &l.core.it;
        let words = |ids: &FxHashSet<Sid>| {
            let mut v = ids
                .iter()
                .map(|id| it.s(*id).to_owned())
                .collect::<Vec<_>>();
            v.sort_unstable();
            v
        };
        let mut slot = FxHashMap::default();
        let mut winners = Vec::new();
        let mut dup = std::collections::BTreeMap::new();
        for (i, s) in l.scopes.iter().enumerate() {
            let i = i as u32;
            let at = *slot.entry(s.module).or_insert_with(|| {
                winners.push(i);
                winners.len() - 1
            });
            if winners[at] != i {
                dup.entry(at).or_insert_with(|| vec![winners[at]]).push(i);
                winners[at] = i;
            }
        }
        let mut names = winners.clone();
        names.sort_unstable_by_key(|i| it.s(l.scopes[*i as usize].module));
        let tests = winners
            .iter()
            .copied()
            .filter(|i| l.scopes[*i as usize].base_ctx & ctx::TEST != 0)
            .collect();
        Self {
            files: inventory(&l.core.facts),
            contexts: l.file_contexts.clone(),
            chosen: idx.modules.iter().map(|m| idx.path_of[m]).collect(),
            stubs: idx
                .modules
                .iter()
                .filter_map(|m| idx.stub_of.get(m).copied())
                .collect(),
            dirs: words(&idx.dirs),
            heads: words(&idx.repo_heads),
            scopes: l.scopes.iter().map(|s| s.file).collect(),
            winners,
            names,
            duplicates: dup.into_values().collect(),
            tests,
        }
    }

    fn restore(
        &self,
        it: &mut Interner,
        facts: &FactSet,
        namer: &ModuleNamer,
        analyzed: &[String],
    ) -> Result<ModuleIndex, String> {
        if self.files != inventory(facts)
            || self.contexts.len() != facts.files.len()
            || !self
                .scopes
                .iter()
                .map(|i| facts.files[*i as usize].path.as_ref())
                .eq(analyzed.iter().map(String::as_str))
        {
            return Err("different scope inventory".into());
        }
        let mut index = ModuleIndex {
            site: facts
                .files
                .iter()
                .map(|f| namer.external.contains_key(&*f.path))
                .collect(),
            module_of_file: facts
                .files
                .iter()
                .map(|f| {
                    let (name, pkg) = namer.module_of(&f.path);
                    (!name.is_empty()).then(|| (it.intern(&name), pkg))
                })
                .collect(),
            modules: Vec::with_capacity(self.chosen.len()),
            path_of: FxHashMap::default(),
            package: FxHashMap::default(),
            stub_of: FxHashMap::default(),
            dirs: self.dirs.iter().map(|s| it.intern(s)).collect(),
            repo_heads: self.heads.iter().map(|s| it.intern(s)).collect(),
        };
        index.path_of.reserve(self.chosen.len());
        index.package.reserve(self.chosen.len());
        for &i in &self.chosen {
            let (m, p) = index.module_of_file[i as usize].ok_or("missing selected module")?;
            index.modules.push(m);
            index.path_of.insert(m, i);
            index.package.insert(m, p);
        }
        for &i in &self.stubs {
            let (m, _) = index.module_of_file[i as usize].ok_or("missing stub")?;
            index.stub_of.insert(m, i);
        }
        Ok(index)
    }
}

impl Link {
    pub fn layout(&self) -> &Layout {
        self.layout
            .get_or_init(|| Arc::new(Layout::from_link(self)))
    }
    pub fn layout_hit(&self) -> bool {
        self.layout_hit
    }
}

pub struct Selection {
    pub layout: Option<Arc<Layout>>,
    pub dirty: std::collections::BTreeSet<String>,
    pub questions: answer::Questions,
}

pub struct Link {
    layout: std::sync::OnceLock<Arc<Layout>>,
    layout_hit: bool,
    deferred_names: Option<Vec<String>>,
    pub used: used::Index,
    pub(crate) membership: Option<answer::views::Membership>,
    pub(crate) symbol_owners: FxHashMap<Sid, Vec<u32>>,
    pending_scopes: Vec<bool>,
    pub(crate) writer_spans: Option<answer::views::Spans>,
    projected: Vec<answer::projection::Projected>,
    pack_postings: Option<answer::projection::Postings>,
    bindings: Option<answer::bindings::Bindings>,
    binding_sites: std::sync::OnceLock<answer::bindings::SiteIndex>,
    pub participants: Option<used::Participants>,
    pub producer_names: usize,
    pub selected_ops: usize,
    pub fact_reads: usize,
    pub fact_files: usize,
    pub late_seed: Vec<String>,
    pub fetched: Vec<String>,
    pub core: Core,
    pub scopes: Vec<Scope>,
    pub scope_of_file: FxHashMap<u32, u32>,
    pub settings: Producing,
    pub edges: EdgeStore,
    pub(crate) index: EdgeIndex,
    /// The id `freeze` gave the link (D253); None while packs may still write.
    freeze_id: Option<u64>,
    pub symbols: Symbols,
    /// What each export module hands out by import (surface.rs `HandOut`).
    pub hand_outs: FxHashMap<Sid, surface::HandOut>,
    /// What each module-level sequence of names holds (produce.rs `Sequences`). It outlives the
    /// fact rows: the `: items` cover reads it.
    pub(crate) sequences: Sequences,
    /// (module, module it reads by a computed name) (produce.rs `computed_reads`): the `: items`
    /// cover cannot tell which list such a read registers.
    pub(crate) computed_reads: FxHashSet<(Sid, Sid)>,
    /// Each place a module names a module by a value the link cannot read exactly, by module, in
    /// words (produce.rs `computed_loads`): in a registration point, the `: items` cover cannot
    /// tell which module it registers.
    pub computed_loads: Vec<(Sid, String)>,
    /// Each call of a registry's loader that names no registry of it, or names it by a value the
    /// link cannot read, by path and line (produce.rs `registry_calls`).
    pub registry_calls: Vec<RegistryCall>,
    /// Each site where a written limit of the reading applies, by path and line, once each
    /// (produce.rs `limit_sites`).
    pub limit_sites: Vec<LimitSite>,
    /// Each line that causes a change that may reach every name of every module, so no module's
    /// names are read, by path and line, once each (produce.rs `poison_origins`).
    pub poison_origins: Vec<(String, u32)>,
    /// (the file of a decorated item, the file of a first-party wrapper limit 12 trusts on it),
    /// once each (produce.rs `item_wrappers`).
    pub item_wrappers: Vec<(String, String)>,
    /// Why a name the reading cannot read is unread, when a binding says it (produce.rs
    /// `unread_causes`).
    pub unread_causes: FxHashMap<(Sid, Sid), &'static str>,
    /// The names a module binds by an import only and binds again by a form the reading cannot
    /// read (produce.rs `rebound_imports`): the item cover reads them before the import.
    pub rebound_imports: FxHashSet<(Sid, Sid)>,
    /// Every name a module or a class body binds by assignment, constants too (produce.rs
    /// `bound`): a name a registration point iterates that holds no list is a constant, not
    /// something the link cannot read.
    pub bound: FxHashSet<(Sid, Sid)>,
    /// The defs and classes the body of a class whose attributes an edge reads defines, as
    /// (module, `Class.NAME`) (produce.rs `defined`).
    pub defined: FxHashSet<(Sid, Sid)>,
    /// The bases of the third-party classes the inherit edges reach (`outside_bases`), by class.
    pub outside_bases: FxHashMap<String, Vec<String>>,
    /// Each `[discovery] reference_names` entry with the definition it resolves to, or None when it
    /// names nothing (`reference_definitions`).
    pub reference_definitions: Vec<(String, Option<String>)>,
    /// `config.first_party` or, when empty, every repo top-level module.
    pub first_party: FxHashSet<Sid>,
    /// `config.dataclass_decorators` and `config.frozen_dataclass_decorators`, for the rules'
    /// symbol facts.
    pub dataclass_kinds: DataclassKinds,
    /// The context of each file's own code by file id, from its path (`base_contexts`): analyzed
    /// or not, so a rule can read where a module an edge names runs (`module_context`).
    pub file_contexts: Vec<u8>,
    pub timings: Timings,
    /// Every repo file's interface by file id, when the link records traces.
    pub interfaces: Vec<(u32, Vec<(String, u64)>)>,
    /// Each analyzed file's work by owner, when the link records it (`LinkConfig::record`).
    pub work: Vec<Option<answer::FileWork>>,
    pending_rows: Vec<bool>,
}

/// The decorators that make a dataclass (`make`), and those of them that always freeze it
/// (hoglint/core/config.py `DataclassDecorators`).
#[derive(Default)]
pub struct DataclassKinds {
    pub make: FxHashSet<String>,
    pub freeze: FxHashSet<String>,
}

/// (module, scope name) of the site of edge `id`, from the parts of a link, so a caller can
/// hold its index mutably at the same time.
fn edge_site(edges: &EdgeStore, scopes: &[Scope], module_scope: Sid, id: u32) -> (Sid, Sid) {
    if let Some(pack) = edges.local_pack(id) {
        (pack.module, pack.scope)
    } else {
        let row = edges.core_row(id);
        let scope = &scopes[row.owner as usize];
        (scope.module, scope.scope_name(row.scope, module_scope))
    }
}

/// The parsed globs of each surface; an error names the config key.
fn surface_paths(key: &str, surfaces: &[SurfaceConfig]) -> Result<Vec<ExportPaths>, String> {
    surfaces
        .iter()
        .map(|surface| ExportPaths::new(&surface.within, &surface.paths))
        .collect::<Result<Vec<_>, _>>()
        .map_err(|e| format!("{key}: {e}"))
}

fn base_contexts(path: &str, tests: &PathGlobs, migrations: &PathGlobs) -> u8 {
    let mut found = if tests.matches(path) {
        ctx::TEST
    } else if migrations.matches(path) {
        ctx::MIGRATION
    } else {
        ctx::PROD
    };
    if path.ends_with(".pyi") {
        found |= ctx::TYPE_ONLY;
    }
    found
}

/// Separate the completed outputs from the scratch maps borrowed by the producers.
struct Produced {
    edges: EdgeStore,
    work: Vec<Option<answer::FileWork>>,
    symbols: Symbols,
    hand_outs: FxHashMap<Sid, surface::HandOut>,
    sequences: Sequences,
    computed_reads: FxHashSet<(Sid, Sid)>,
    computed_loads: Vec<(Sid, String)>,
    registry_calls: Vec<RegistryCall>,
    limit_sites: Vec<LimitSite>,
    poison_origins: Vec<(usize, u32)>,
    item_wrappers: Vec<(String, String)>,
    unread_causes: FxHashMap<(Sid, Sid), &'static str>,
    rebound_imports: FxHashSet<(Sid, Sid)>,
    bound: FxHashSet<(Sid, Sid)>,
    defined: FxHashSet<(Sid, Sid)>,
}

impl Produced {
    fn take(producers: &mut Producers) -> Produced {
        use std::mem::take;
        Produced {
            edges: take(&mut producers.edges),
            work: take(&mut producers.journal.files),
            symbols: take(&mut producers.symbols),
            hand_outs: take(&mut producers.hand_outs),
            sequences: take(&mut producers.sequences),
            computed_reads: take(&mut producers.computed_reads),
            computed_loads: take(&mut producers.computed_loads),
            registry_calls: take(&mut producers.registry_calls),
            limit_sites: take(&mut producers.limit_sites),
            poison_origins: take(&mut producers.poison_origins),
            item_wrappers: take(&mut producers.item_wrappers),
            unread_causes: take(&mut producers.unread_causes),
            rebound_imports: take(&mut producers.rebound_imports),
            bound: take(&mut producers.bound),
            defined: take(&mut producers.defined),
        }
    }
}

impl Link {
    pub fn build(config: &LinkConfig, it: Interner, facts: FactSet) -> Result<Link, String> {
        Self::build_with(
            config,
            it,
            facts,
            &std::collections::HashMap::new(),
            &used::Index::new(),
            None,
            None,
            None,
        )
    }

    /// Recompute sources missing from the selected answers. Clean
    /// writes must run at their old pass, before a dirty producer asks.
    #[expect(
        clippy::too_many_lines,
        reason = "the build steps in their order, sharing local state"
    )]
    #[expect(
        clippy::too_many_arguments,
        reason = "a full link and a keyed link share the same producer passes"
    )]
    pub fn build_with(
        config: &LinkConfig,
        mut it: Interner,
        mut facts: FactSet,
        stored: &std::collections::HashMap<String, Vec<u8>>,
        used: &used::Index,
        fetch: Option<facts::Fetch>,
        cached: Option<&[u8]>,
        selection: Option<&Selection>,
    ) -> Result<Link, String> {
        let mut timings = Timings::default();
        let started = Instant::now();
        let tests = PathGlobs::new(&config.test_paths).map_err(|e| format!("test_paths: {e}"))?;
        let migrations =
            PathGlobs::new(&config.migration_paths).map_err(|e| format!("migration_paths: {e}"))?;
        let external: FxHashMap<String, String> = config.external.iter().cloned().collect();
        let namer = ModuleNamer::new(&config.source_roots, external);
        let layout = selection.and_then(|s| s.layout.as_ref());
        let index = if let Some(plan) = layout {
            plan.restore(&mut it, &facts, &namer, &config.analyzed)?
        } else {
            ModuleIndex::build(&mut it, &facts, &namer, &config.first_party)
        };
        let first_party: FxHashSet<Sid> = if config.first_party.is_empty() {
            index.repo_heads.clone()
        } else {
            config
                .first_party
                .iter()
                .map(|head| it.intern(head))
                .collect()
        };
        let (file_contexts, analyzed) = if let Some(plan) = layout {
            let rows = plan
                .scopes
                .iter()
                .map(|&file| (file, plan.contexts[file as usize]))
                .collect();
            (plan.contexts.clone(), rows)
        } else {
            let file_of: FxHashMap<&str, u32> = facts
                .files
                .iter()
                .enumerate()
                .map(|(i, f)| (&*f.path, i as u32))
                .collect();
            let file_contexts: Vec<u8> = facts
                .files
                .iter()
                .map(|file| base_contexts(&file.path, &tests, &migrations))
                .collect();
            let analyzed: Vec<(u32, u8)> = config
                .analyzed
                .iter()
                .filter(|path| !namer.external.contains_key(path.as_str()))
                .filter_map(|path| {
                    file_of
                        .get(path.as_str())
                        .map(|&file| (file, file_contexts[file as usize]))
                })
                .collect();
            drop(file_of);
            (file_contexts, analyzed)
        };
        let contract_surfaces = surface_paths("contract_surfaces", &config.contract_surfaces)?;
        let export_surfaces = surface_paths("export_surfaces", &config.export_surfaces)?;
        let settings = Producing::new(&mut it, config, contract_surfaces, export_surfaces);
        let observing = demand::observe(&mut facts.files, config.record);
        let mut core = Core::new(it, Arc::new(facts), namer, index);
        let record = config.record;
        core.rec.on = config.trace || record;
        let mut scopes: Vec<Scope> = analyzed
            .iter()
            .map(|&(file, base)| core.new_scope(file, base))
            .collect();
        let scope_of_file: FxHashMap<u32, u32> = scopes
            .iter()
            .enumerate()
            .map(|(i, s)| (s.file, i as u32))
            .collect();
        let started = timings.mark("index_scopes", started);
        let facts = core.facts.clone();
        let clean = if let Some(selection) = selection {
            let mut inputs = answer::select_inputs(
                &mut core.it,
                stored,
                &selection.questions,
                &selection.dirty,
            )?;
            let writers = scopes
                .iter()
                .map(|s| {
                    let p = facts.files[s.file as usize].path.as_ref();
                    (!selection.dirty.contains(p)).then(|| inputs.remove(p).unwrap_or_default())
                })
                .collect();
            if !inputs.is_empty() {
                return Err("unknown input owner".into());
            }
            writers
        } else {
            if !stored.is_empty() {
                return Err("writer inputs require a selection".into());
            }
            Vec::new()
        };
        let partial = fetch.is_some();
        if let Some(loader) = fetch {
            facts.install(&mut core.it, loader);
        }
        if !record && !clean.is_empty() {
            return Err("partial link needs a journal".into());
        }
        let dirty: Vec<_> = (0..scopes.len())
            .map(|i| clean.get(i).is_none_or(Option::is_none))
            .collect();
        let selected_ops = clean
            .iter()
            .flatten()
            .flat_map(|w| &w.segments)
            .map(|s| s.ops.len())
            .sum();
        let mut by_path = FxHashMap::default();
        let mut selected = Vec::new();
        if !used.is_empty() {
            for (i, s) in scopes.iter().enumerate() {
                by_path.insert(facts.files[s.file as usize].path.as_ref(), i);
                if dirty[i] {
                    selected.push(i);
                }
            }
        }
        let schedule = produce::Schedule::new(&clean);
        let mut producers = Producers {
            schedule: &schedule,
            observing: &observing,
            by_path: &by_path,
            dirty: &selected,
            used,
            clean: &clean,
            core: &mut core,
            facts: &facts,
            scopes: produce::ProducerScopes {
                fetched: if partial {
                    (0..scopes.len())
                        .map(|_| std::sync::OnceLock::new())
                        .collect()
                } else {
                    Vec::new()
                },
                rows: &mut scopes,
                facts: &facts,
            },
            settings: &settings,
            first_party: &first_party,
            edges: EdgeStore::default(),
            symbols: Symbols::default(),
            aliases: FxHashMap::default(),
            scope_of_file: &scope_of_file,
            expansions: FxHashMap::default(),
            fields: FxHashMap::default(),
            roots: FxHashMap::default(),
            hand_outs: FxHashMap::default(),
            dataclass_bases: FxHashMap::default(),
            sequences: FxHashMap::default(),
            file_touches: FileTouches::default(),
            map_chains: std::cell::OnceCell::new(),
            read_classes: FxHashSet::default(),
            declared: FxHashMap::default(),
            registrable: FxHashMap::default(),
            computed_reads: FxHashSet::default(),
            attributes: FxHashMap::default(),
            bound: FxHashSet::default(),
            defined: FxHashSet::default(),
            path_lists: FxHashSet::default(),
            computed_loads: Vec::new(),
            registry_calls: Vec::new(),
            member_loaders: FxHashMap::default(),
            limit_sites: Vec::new(),
            item_wrappers: Vec::new(),
            unread_causes: FxHashMap::default(),
            rebound_imports: FxHashSet::default(),
            foreign: FxHashMap::default(),
            class_stores: FxHashMap::default(),
            values: FxHashMap::default(),
            touched_classes: FxHashSet::default(),
            based_classes: FxHashSet::default(),
            path_changed: false,
            hooks_touched: false,
            iter_reads: Vec::new(),
            touched_modules: FxHashSet::default(),
            handed: Vec::new(),
            touching: FxHashSet::default(),
            poisoned_modules: FxHashSet::default(),
            poison_all: false,
            poison_origins: Vec::new(),
            patched_builtins: FxHashSet::default(),
            monkeypatch: None,
            journal: answer::Journal::new(record, scope_of_file.len()),
            pass: 0,
        };
        producers.run();
        let produced = Produced::take(&mut producers);
        drop(producers);

        let Produced {
            mut edges,
            mut work,
            symbols,
            hand_outs,
            sequences,
            computed_reads,
            computed_loads,
            mut registry_calls,
            mut limit_sites,
            poison_origins,
            mut item_wrappers,
            unread_causes,
            rebound_imports,
            bound,
            defined,
        } = produced;
        if record {
            // Each owner reads the finished journal and orders only its own rows.
            work.par_iter_mut().enumerate().for_each(|(owner, slot)| {
                if clean.get(owner).is_some_and(Option::is_some) {
                    return;
                }
                let found = slot.get_or_insert_with(answer::FileWork::default);
                found.reads = core.rec.trace_rows(owner, &core.it);
                found.writes = core.rec.write_rows(owner, &core.it);
            });
            demand::finish(&core, &mut work);
        }
        if !clean.is_empty() {
            for (slot, old) in work.iter_mut().zip(clean) {
                if old.is_some() {
                    *slot = old;
                }
            }
        }

        edges.rows.shrink_to_fit();
        edges.via.shrink_to_fit();
        edges.attrs.shrink_to_fit();
        registry_calls.sort();
        limit_sites.sort();
        limit_sites.dedup();
        let mut poison_origins: Vec<(String, u32)> = poison_origins
            .into_iter()
            .map(|(owner, line)| {
                let file = scopes[owner].file as usize;
                (core.facts.files[file].path.to_string(), line)
            })
            .collect();
        poison_origins.sort();
        poison_origins.dedup();
        item_wrappers.sort();
        item_wrappers.dedup();
        let producer_names = core.names_resolved;
        let used = if partial {
            used.clone()
        } else {
            let next = used::update(&mut core, &scopes, &work, used, &dirty);
            if record {
                demand::reverse(&core, &mut work, &next, &dirty);
            }
            next
        };
        // Observe late table lookups separately from the producer
        // journal. Replay memo dependencies too: a cold producer may
        // already have resolved the same name.
        if record && !partial {
            core.late_modules = Some(FxHashSet::default());
            core.rec.on = true;
            core.rec.enter(work.len(), work.len() + 1);
        }
        let (outside_bases, reference_definitions) = if selection.is_some() && cached.is_none() {
            (FxHashMap::default(), Vec::new())
        } else if let Some(data) = cached {
            if dirty.iter().any(|b| *b) {
                return Err("late answers on changed inputs".into());
            }
            serde_json::from_slice(data).map_err(|e| e.to_string())?
        } else {
            let mut bases: Vec<_> = answer::outside(&edges.rows).collect();
            for writer in work.iter().flatten() {
                bases.extend_from_slice(&writer.external);
            }
            let outside_bases = Self::outside_bases(&mut core, bases, &settings.names.builtins);
            let reference_definitions =
                Self::reference_definitions(&mut core, &config.reference_names);
            (outside_bases, reference_definitions)
        };
        let mut late_seed = Vec::new();
        if let Some(mut modules) = core.late_modules.take() {
            core.rec.leave();
            core.rec.on = false;
            modules.extend(core.rec.trace(work.len()).map(|(_, m, _)| m));
            for m in modules {
                for &id in core
                    .index
                    .path_of
                    .get(&m)
                    .into_iter()
                    .chain(core.index.stub_of.get(&m))
                {
                    late_seed.push(core.facts.files[id as usize].path.to_string());
                }
            }
            late_seed.sort();
            late_seed.dedup();
        }
        core.rec.release();
        edges.kind_names = KIND_NAMES.iter().map(|kind| core.it.intern(kind)).collect();
        edges.producers = (0..KIND_NAMES.len() as u8)
            .map(|kind| core.it.intern(&Self::producer_name(kind)))
            .collect();
        let started = timings.mark("producers", started);
        let mut interfaces = Vec::new();
        if config.trace && !partial {
            interfaces = trace::interfaces(&core);
            timings.mark("interfaces", started);
        }
        let fetched = facts.fetched()?;
        Ok(Link {
            late_seed,
            layout_hit: layout.is_some(),
            layout: layout
                .cloned()
                .map_or_else(std::sync::OnceLock::new, std::sync::OnceLock::from),
            deferred_names: (selection.is_some() && cached.is_none())
                .then(|| config.reference_names.clone()),
            used,
            membership: None,
            symbol_owners: FxHashMap::default(),
            pending_scopes: Vec::new(),
            writer_spans: None,
            bindings: None,
            projected: Vec::new(),
            pack_postings: None,
            binding_sites: std::sync::OnceLock::new(),
            participants: None,
            producer_names,
            selected_ops,
            fact_reads: facts.files.len(),
            fact_files: facts.files.len(),
            fetched,
            core,
            scopes,
            scope_of_file,
            settings,
            edges,
            index: EdgeIndex::default(),
            freeze_id: None,
            symbols,
            hand_outs,
            sequences,
            computed_reads,
            computed_loads,
            registry_calls,
            limit_sites,
            poison_origins,
            item_wrappers,
            unread_causes,
            rebound_imports,
            bound,
            defined,
            outside_bases,
            reference_definitions,
            first_party,
            dataclass_kinds: DataclassKinds {
                make: config.dataclass_decorators.iter().cloned().collect(),
                freeze: config.frozen_dataclass_decorators.iter().cloned().collect(),
            },
            file_contexts,
            timings,
            interfaces,
            pending_rows: dirty.iter().map(|b| !b).collect(),
            work,
        })
    }

    pub fn participants(&self, mut prior: used::Participants) -> used::Participants {
        let it = &self.core.it;
        for ((scope, slot), pending) in self.scopes.iter().zip(&self.work).zip(&self.pending_rows) {
            if *pending {
                continue;
            }
            let Some(work) = slot else { continue };
            let path = &self.core.facts.files[scope.file as usize].path;
            let questions: Vec<_> = work
                .reads
                .iter()
                .filter(|(_, name, bits)| {
                    bits & (1 << trace::Kind::Used as u8) != 0 && !matches!(it.s(*name), "" | "*")
                })
                .map(|(m, n, _)| (it.s(*m).to_owned(), it.s(*n).to_owned()))
                .collect();
            let external: Vec<_> = answer::outside(&work.rows)
                .map(|t| (it.s(t.m).to_owned(), it.s(t.s).to_owned()))
                .collect();
            if questions.is_empty() && external.is_empty() {
                prior.remove(path.as_ref());
            } else {
                prior.insert(path.to_string(), (questions, external));
            }
        }
        prior
    }

    /// The selected link can answer these reads before any consumer
    /// opens a row. New reverse names still consider every old writer.
    pub fn finish_selected(&mut self, mut prior: used::Participants) -> Result<usize, String> {
        let dirty: Vec<_> = self.pending_rows.iter().map(|b| !*b).collect();
        let paths: FxHashSet<_> = self
            .scopes
            .iter()
            .map(|s| self.core.facts.files[s.file as usize].path.as_ref())
            .collect();
        prior.retain(|p, _| paths.contains(p.as_str()));
        let current = self.participants(prior);
        let mut next = used::Index::new();
        let mut bases = Vec::new();
        for (questions, external) in current.values() {
            for (m, n) in questions {
                next.entry(m.clone())
                    .or_default()
                    .entry(n.clone())
                    .or_default();
            }
            for (m, s) in external {
                bases.push(resolve::Ent {
                    m: self.core.it.intern(m),
                    s: self.core.it.intern(s),
                });
            }
        }
        self.used = used::complete(&mut self.core, &self.scopes, &self.used, &dirty, next);
        demand::reverse(&self.core, &mut self.work, &self.used, &dirty);
        let before = self.core.facts.fetched()?;
        if let Some(names) = self.deferred_names.take() {
            self.outside_bases =
                Self::outside_bases(&mut self.core, bases, &self.settings.names.builtins);
            self.reference_definitions = Self::reference_definitions(&mut self.core, &names);
        }
        self.participants = Some(current);
        let fetched = self.core.facts.fetched()?;
        let old: FxHashSet<_> = before.into_iter().collect();
        self.late_seed = fetched
            .iter()
            .filter(|p| !old.contains(*p))
            .cloned()
            .collect();
        Ok(fetched.len().saturating_sub(self.fetched.len()))
    }

    fn complete_late(&mut self, names: &[String]) {
        let mut bases: Vec<_> = answer::outside(&self.edges.rows).collect();
        for writer in self.work.iter().flatten() {
            bases.extend_from_slice(&writer.external);
        }
        self.outside_bases =
            Self::outside_bases(&mut self.core, bases, &self.settings.names.builtins);
        self.reference_definitions = Self::reference_definitions(&mut self.core, names);
    }

    /// Reconcile the shared suffix only after the final late lookup.
    pub fn resume_consumers(&mut self) {
        self.core.facts.resume(&mut self.core.it);
        self.pending_scopes = self
            .scopes
            .iter()
            .map(|s| self.core.facts.files[s.file as usize].pending())
            .collect();
    }
    pub fn finish_consumers(&mut self) {
        self.core.it.finish_shared();
    }
    /// The indexed site names answer edge queries. Local name resolution
    /// alone needs the file's bindings and the complete function scopes.
    pub fn ensure_scope(&mut self, index: usize) {
        if let Some(pending) = self.pending_scopes.get_mut(index)
            && std::mem::take(pending)
        {
            let scope = &self.scopes[index];
            self.scopes[index] = Scope::from_rows(
                &mut self.core.it,
                scope.file,
                scope.module,
                scope.is_package,
                scope.base_ctx,
                &self.core.facts.files[scope.file as usize],
            );
        }
    }

    pub fn consumer_interner(&mut self) -> Interner {
        self.core.it.finish_shared();
        std::mem::take(&mut self.core.it)
    }

    /// Build pack inputs once. A newly asked Used question also needs
    /// these records to construct its future negative posting.
    pub fn attach_inputs(&mut self, it: Interner, all: FactSet, trace: bool) -> Result<(), String> {
        let facts = self.core.facts.clone();
        if !all
            .files
            .iter()
            .map(|f| &f.path)
            .eq(facts.files.iter().map(|f| &f.path))
        {
            return Err("different pack inventory".into());
        }
        self.core.it = it;
        self.core.facts = Arc::new(all);
        if let Some(names) = self.deferred_names.take() {
            self.complete_late(&names);
        }
        for scope in &mut self.scopes {
            if facts.files[scope.file as usize].missing.is_some() {
                *scope = self.core.new_scope(scope.file, scope.base_ctx);
            }
        }
        if self.participants.is_none() {
            let dirty: Vec<_> = self.pending_rows.iter().map(|b| !b).collect();
            self.used = used::update(&mut self.core, &self.scopes, &self.work, &self.used, &dirty);
            demand::reverse(&self.core, &mut self.work, &self.used, &dirty);
        }
        if trace {
            self.interfaces = trace::interfaces(&self.core);
        }
        Ok(())
    }

    /// What each listed reference name resolves to, as `named_references` reads a use of it: the
    /// definition behind any re-export, None when the name names nothing. The rules run after the
    /// fact rows are released, so the link answers this while it still has them.
    fn reference_definitions(core: &mut Core, names: &[String]) -> Vec<(String, Option<String>)> {
        names
            .iter()
            .map(|name| {
                let dotted = core.it.intern(name);
                let found = match core.resolve_dotted(dotted) {
                    (Some(hit), rest) if rest.is_empty() => core
                        .classify(dotted, Some(hit))
                        .target
                        .map(|target| core.ent_text(target)),
                    _ => None,
                };
                (name.clone(), found)
            })
            .collect()
    }

    /// The bases of every third-party class an inherit edge reaches, read from its sources where
    /// the run reads them (`[discovery] external`), by the class's name: no repo file declares
    /// such a class, so no inherit edge names its bases. A base that resolves to a class counts by
    /// its name, a builtin as `builtins.<name>`; any other base is left out, as a third-party
    /// base whose sources the run does not read ends a lineage.
    fn outside_bases(
        core: &mut Core,
        mut queue: Vec<resolve::Ent>,
        builtins: &FxHashSet<Sid>,
    ) -> FxHashMap<String, Vec<String>> {
        let mut out: FxHashMap<String, Vec<String>> = FxHashMap::default();
        while let Some(class) = queue.pop() {
            let name = core.ent_text(class);
            if out.contains_key(&name) {
                continue;
            }
            let Some((file, idx)) = core.located(class) else {
                continue;
            };
            let facts = core.facts.clone();
            let mut bases = Vec::new();
            for base in &facts.files[file as usize].defs[idx as usize].bases {
                if let Some(found) = core.resolve_class(class.m, base) {
                    bases.push(core.ent_text(found));
                    queue.push(found);
                } else if let facts::V::Chain(chain) = base
                    && builtins.contains(chain)
                    && core.binding_of(class.m, *chain).is_none()
                {
                    bases.push(format!("builtins.{}", core.it.s(*chain)));
                }
            }
            out.insert(name, bases);
        }
        out
    }

    pub fn producer_name(kind: u8) -> String {
        format!("core-{}@1", KIND_NAMES[kind as usize])
    }

    pub fn context_names(mask: u8) -> Vec<&'static str> {
        let mut names: Vec<&'static str> = CONTEXT_NAMES
            .iter()
            .enumerate()
            .filter(|(bit, _)| mask & (1 << bit) != 0)
            .map(|(_, n)| *n)
            .collect();
        names.sort_unstable();
        names
    }

    /// The interned name of an edge kind; None for a kind no edge has.
    pub fn kind_sid(&self, kind: &str) -> Option<Sid> {
        self.core.it.get(kind)
    }

    /// Freezes the link once the last pack output is applied (D253): builds the edge indexes
    /// the rules read (by kind, by source module), so they read the link through `&self`, and
    /// gives it an id no other freeze in this process has. `Rules` keeps the id of the link it
    /// was made over and reads no other. Freezing a frozen link gives its id again.
    pub fn freeze(&mut self) -> u64 {
        if let Some(id) = self.freeze_id {
            return id;
        }
        self.index.build_by_kind(&self.edges);
        self.build_sources();
        let id = NEXT_FREEZE.fetch_add(1, Ordering::Relaxed);
        self.freeze_id = Some(id);
        id
    }

    /// The edge indexes `freeze` builds, without freezing: a focused check reads the edges of
    /// the views it installed so far to choose the next ones (hoglint/focused/link.py). The next
    /// `open_candidates` drops them, and `freeze` builds them again over its table.
    pub fn build_unfrozen_index(&mut self) {
        self.index.build_by_kind(&self.edges);
        self.build_sources();
    }

    /// The id `freeze` gave the link, or None before it.
    pub fn freeze_id(&self) -> Option<u64> {
        self.freeze_id
    }

    /// An error once the link is frozen: `what` came after the last pack output (D253).
    pub fn writable(&self, what: &str) -> Result<(), String> {
        if self.freeze_id.is_some() {
            return Err(format!(
                "the link is frozen for the rules; {what} came after the last pack output"
            ));
        }
        Ok(())
    }

    /// Edges of `kind` from one source module, in graph order. The link must be frozen.
    pub fn ids_from(&self, kind: Sid, module: Sid) -> &[u32] {
        self.index.module_ids(kind, module)
    }

    /// Source modules of `kind`, in the order their first edge appears. The link must be
    /// frozen.
    pub fn source_modules(&self, kind: Sid) -> &[Sid] {
        self.index.module_order(kind)
    }

    /// Edges of `kind`, core and pack, in graph order, for the binding in either phase: in the
    /// pack phase it builds the index by kind, if a pack edge dropped it; on a frozen link the
    /// freeze built it, so it builds nothing.
    pub fn pack_ids_of_kind(&mut self, kind: Sid) -> &[u32] {
        self.index.of_kind(&self.edges, kind)
    }

    /// Edges of `kind` whose resolved origin is one of `targets`, for the binding in either
    /// phase: a frozen link only reads its indexes, an open one builds what it reads.
    pub fn pack_ids_to(&mut self, kind: Sid, targets: &[resolve::Ent]) -> Vec<u32> {
        if self.freeze_id.is_some() {
            return self.index.to_targets_read(&self.edges, kind, targets);
        }
        if let Some(postings) = &self.pack_postings
            && matches!(
                self.core.it.s(kind),
                "import" | "decorate" | "dotted-path" | "rebind"
            )
        {
            let mut ids: Vec<u32> = targets
                .iter()
                .filter_map(|&t| postings.targets.get(&(kind, t)))
                .flatten()
                .copied()
                .collect();
            for (i, row) in self.edges.pack.iter().enumerate() {
                if row.kind == kind {
                    let id = (self.edges.core_len() + i) as u32;
                    if self
                        .edges
                        .targets_of(id)
                        .iter()
                        .any(|t| targets.contains(t))
                    {
                        ids.push(id);
                    }
                }
            }
            ids.sort_unstable();
            ids.dedup();
            return ids;
        }
        self.index.to_targets(&self.edges, kind, targets)
    }

    /// Edges of `kind` whose surface's last dotted part is one of `names`, for the binding in
    /// either phase: a frozen link looks the names up and interns none; an open one interns
    /// them and builds the index it reads.
    pub fn pack_ids_spelled(&mut self, kind: Sid, names: &[String]) -> Vec<u32> {
        if self.freeze_id.is_some() {
            let names: Vec<&str> = names.iter().map(String::as_str).collect();
            return self
                .index
                .spelled_read(&self.core.it, &self.edges, kind, &names);
        }
        let names: Vec<Sid> = names.iter().map(|name| self.core.it.intern(name)).collect();
        if let Some(postings) = &self.pack_postings
            && matches!(
                self.core.it.s(kind),
                "import" | "decorate" | "dotted-path" | "rebind"
            )
        {
            let mut ids: Vec<u32> = names
                .iter()
                .filter_map(|&t| postings.spelling.get(&(kind, t)))
                .flatten()
                .copied()
                .collect();
            for (i, row) in self.edges.pack.iter().enumerate() {
                if row.kind == kind
                    && row.surface != intern::EMPTY
                    && names.contains(&self.core.it.last(row.surface))
                {
                    ids.push((self.edges.core_len() + i) as u32);
                }
            }
            ids.sort_unstable();
            ids.dedup();
            return ids;
        }
        self.index
            .spelled(&mut self.core.it, &self.edges, kind, &names)
    }

    /// `ids_from` through `&mut`, for the binding in either phase: in the pack phase it builds
    /// the index by source module alone, if a pack edge dropped it; on a frozen link the freeze
    /// built it, so it builds nothing.
    pub fn pack_ids_from(&mut self, kind: Sid, module: Sid) -> &[u32] {
        self.build_sources();
        self.index.module_ids(kind, module)
    }

    /// `source_modules` through `&mut`, for the binding in either phase: in the pack phase it
    /// builds the index by source module alone, if a pack edge dropped it; on a frozen link the
    /// freeze built it, so it builds nothing.
    pub fn pack_source_modules(&mut self, kind: Sid) -> &[Sid] {
        self.build_sources();
        self.index.module_order(kind)
    }

    /// Builds the index by source module, each edge under its site's module, if a pack edge
    /// dropped it.
    fn build_sources(&mut self) {
        let (edges, scopes) = (&self.edges, &self.scopes);
        self.index.build_sources(edges, |id| {
            edges.local_pack(id).map_or_else(
                || scopes[edges.core_owner(id) as usize].module,
                |p| p.module,
            )
        });
    }

    /// (module, scope name) of the site of edge `id`.
    pub fn site_of(&self, id: u32) -> (Sid, Sid) {
        edge_site(&self.edges, &self.scopes, self.settings.module_scope, id)
    }

    pub fn module_of_edge(&self, id: u32) -> Sid {
        self.edges.local_pack(id).map_or_else(
            || self.scopes[self.edges.core_owner(id) as usize].module,
            |p| p.module,
        )
    }

    /// The record of the site of edge `id`: its file id, or `path_key` of a pack edge whose
    /// path names no record. A key, not an index.
    pub fn file_key(&self, id: u32) -> u32 {
        match self.edges.local_pack(id) {
            Some(pack) if pack.file == NO_FILE => 0x8000_0000 | pack.path,
            Some(pack) => pack.file,
            None => self.edges.core_file(id),
        }
    }

    pub fn path_of_edge(&self, id: u32) -> &str {
        match self.edges.local_pack(id) {
            Some(pack) => self.core.it.s(pack.path),
            None => &self.core.facts.files[self.edges.core_file(id) as usize].path,
        }
    }

    /// (line, column) of the site of edge `id`.
    pub fn line_col(&self, id: u32) -> (u32, u32) {
        if let Some(pack) = self.edges.local_pack(id) {
            (pack.line, pack.col)
        } else {
            let row = self.edges.core_row(id);
            (row.line, row.col)
        }
    }

    /// Appends pack edges after every edge the link holds, and drops the indexes built so far.
    /// `items` are (item, rows) runs of the new rows, in order, made by a step of `pack`; rows
    /// past the runs belong to no item. A frozen link refuses them.
    pub fn add_pack(
        &mut self,
        rows: Vec<NewPackRow>,
        pack: Sid,
        items: &[(Sid, u32)],
    ) -> Result<(), String> {
        self.writable("an edge")?;
        self.edges.by_item.take();
        let mut start = self.edges.pack.len() as u32;
        let end = start + rows.len() as u32;
        for &(item, count) in items {
            if count > 0 && start < end {
                self.edges.pack_runs.push(PackRun { start, pack, item });
            }
            start += count;
        }
        if start < end {
            self.edges.pack_runs.push(PackRun {
                start,
                pack,
                item: intern::EMPTY,
            });
        }
        for new in rows {
            let targets = (self.edges.targets.len() as u32, new.targets.len() as u32);
            self.edges.targets.extend(new.targets.iter().copied());
            let via = (self.edges.via.len() as u32, new.via.len() as u32);
            self.edges.via.extend(new.via.iter().copied());
            let attrs = (self.edges.attrs.len() as u32, new.attrs.len() as u32);
            self.edges.attrs.extend(new.attrs.iter().copied());
            self.edges.pack.push(PackRow {
                kind: new.kind,
                producer: new.producer,
                path: new.path,
                file: new.file,
                module: new.module,
                scope: new.scope,
                line: new.line,
                col: new.col,
                surface: new.surface,
                targets,
                res: new.res,
                ctx: new.ctx,
                via,
                use_: new.use_,
                shape: new.shape,
                shape_detail: new.shape_detail,
                attrs,
            });
        }
        self.index.forget();
        Ok(())
    }

    /// One edge in the parity tool's normalized form: every Edge field and attr.
    pub fn edge_json(&self, at: usize) -> J {
        let id = at as u32;
        let core = &self.core;
        let it = &core.it;
        let edges = &self.edges;
        let (module, scope) = self.site_of(id);
        let (line, col) = self.line_col(id);
        let targets: Vec<String> = edges
            .targets_of(id)
            .iter()
            .map(|&t| core.ent_text(t))
            .collect();
        let via: Vec<String> = edges
            .via_of_id(id)
            .iter()
            .map(|&e| core.ent_text(e))
            .collect();
        let attrs: Vec<J> = edges
            .attrs_with(id)
            .map(|&(k, v)| json!([it.s(k), it.s(v)]))
            .collect();
        let (shape, shape_detail) = edges.shape_of(id);
        json!([
            it.s(edges.kind_of(id)),
            self.path_of_edge(id),
            it.s(module),
            it.s(scope),
            line,
            col,
            it.s(edges.surface_of(id)),
            targets,
            edges.res_of(id).name(),
            Self::context_names(edges.ctx_of(id)),
            it.s(edges.producer_of(id)),
            via,
            it.s(edges.use_of(id)),
            it.s(shape),
            it.s(shape_detail),
            attrs,
        ])
    }

    /// `graph.symbols` in insertion order: [symbol, kind, path].
    pub fn symbols_json(&self) -> Vec<J> {
        let kinds = ["def", "async", "class"];
        self.symbols
            .order
            .iter()
            .map(|&(name, kind, file)| {
                json!([
                    self.core.it.s(name),
                    kinds[kind as usize],
                    &*self.core.facts.files[file as usize].path
                ])
            })
            .collect()
    }

    /// `graph.modules`: repo modules with a file, in the Python index's insertion order.
    pub fn modules_json(&self) -> Vec<J> {
        let index = &self.core.index;
        index
            .modules
            .iter()
            .filter_map(|module| {
                let file = index.path_of[module];
                (!index.site[file as usize]).then(|| {
                    json!([
                        self.core.it.s(*module),
                        &*self.core.facts.files[file as usize].path
                    ])
                })
            })
            .collect()
    }

    /// What `SymbolFacts` reads of the inherit or decorate edges, core and pack, in graph order:
    /// (owner symbol, surface, names, frozen, called, resolved) where the owner is "module.<class
    /// or decorated attr>", the names are the targets, `?<surface>` when unresolved, else the
    /// surface, frozen says a decorator call passed `frozen=True`, called says the edge has the
    /// attr `called=1`, resolved says the edge resolved to first-party code and classes is the
    /// edge's `classes` attr ("" when it has none).
    pub fn class_facts(&self, kind: Sid, owner_attr: &str) -> Vec<ClassFact> {
        self.module_class_facts(kind, owner_attr, None)
            .into_iter()
            .map(|(_, fact)| fact)
            .collect()
    }

    /// `class_facts` with the module of each edge, over the edges of `modules` only (every
    /// module: None), still in graph order. The index must be built (`freeze`, or
    /// `build_unfrozen_index` before it).
    pub fn module_class_facts(
        &self,
        kind: Sid,
        owner_attr: &str,
        modules: Option<&[Sid]>,
    ) -> Vec<(Sid, ClassFact)> {
        let Some(owner_key) = self.core.it.get(owner_attr) else {
            return Vec::new();
        };
        let one = self.core.it.get("1");
        let frozen = (self.core.it.get("frozen"), one);
        let called = (self.core.it.get("called"), one);
        let classes_key = self.core.it.get("classes");
        let ids: Vec<u32> = match modules {
            None => self.index.kind_ids(kind).to_vec(),
            Some(modules) => {
                let mut ids: Vec<u32> = modules
                    .iter()
                    .flat_map(|&module| self.index.module_ids(kind, module))
                    .copied()
                    .collect();
                ids.sort_unstable();
                ids.dedup();
                ids
            }
        };
        let core = &self.core;
        let edges = &self.edges;
        let mut out = Vec::new();
        for id in ids {
            let Some(&(_, owner)) = edges.attrs_with(id).find(|(k, _)| *k == owner_key) else {
                continue;
            };
            if owner == intern::EMPTY {
                continue;
            }
            let module = self.module_of_edge(id);
            let surface = core.it.s(edges.surface_of(id)).to_string();
            let targets = edges.targets_of(id);
            let names = if edges.res_of(id) == scope::Res::Unresolved {
                vec![format!("?{surface}")]
            } else if !targets.is_empty() {
                targets
                    .iter()
                    .map(|&target| core.ent_text(target))
                    .collect()
            } else if surface.is_empty() {
                Vec::new()
            } else {
                vec![surface.clone()]
            };
            let has_pair = |pair: (Option<Sid>, Option<Sid>)| match pair {
                (Some(key), Some(one)) => edges.attrs_with(id).any(|&found| found == (key, one)),
                _ => false,
            };
            out.push((
                module,
                (
                    format!("{}.{}", core.it.s(module), core.it.s(owner)),
                    surface,
                    names,
                    has_pair(frozen),
                    has_pair(called),
                    edges.res_of(id) == scope::Res::Resolved,
                    classes_key
                        .and_then(|key| edges.attrs_with(id).find(|(k, _)| *k == key))
                        .map_or(String::new(), |&(_, value)| core.it.s(value).to_string()),
                ),
            ));
        }
        out
    }

    /// Edge kinds in the order their first edge appears: core kinds, then the kinds packs added.
    pub fn kind_order(&self) -> Vec<Sid> {
        let mut out: Vec<Sid> = Vec::new();
        for id in 0..self.edges.core_len() as u32 {
            let kind = self.edges.kind_of(id);
            if !out.contains(&kind) {
                out.push(kind);
            }
        }
        for pack in &self.edges.pack {
            if !out.contains(&pack.kind) {
                out.push(pack.kind);
            }
        }
        out
    }

    pub fn first_party_heads(&self) -> Vec<&str> {
        let mut out: Vec<&str> = self
            .first_party
            .iter()
            .map(|&s| self.core.it.s(s))
            .collect();
        out.sort_unstable();
        out
    }
}

impl Link {
    /// Estimated heap bytes per part, in a fixed order.
    /// Drops the rows of the query kinds no pack declares (`FactSet::release_kinds`). False when
    /// another holder shares the fact set, so nothing is dropped. A frozen link refuses it.
    pub fn release_kinds(&mut self, kept: &[String]) -> Result<bool, String> {
        self.writable("a release of edge kinds")?;
        let Some(facts) = Arc::get_mut(&mut self.core.facts) else {
            return Ok(false);
        };
        facts.release_kinds(kept);
        Ok(true)
    }

    /// Drops every record's fact rows (`FactSet::release_rows`), and with them what only
    /// resolution reads: the module tables, the resolver caches and the scopes' bindings. False
    /// when another holder shares the fact set, so nothing is dropped. A frozen link refuses it.
    pub fn release_facts(&mut self) -> Result<bool, String> {
        self.writable("a release of the fact rows")?;
        let Some(facts) = Arc::get_mut(&mut self.core.facts) else {
            return Ok(false);
        };
        facts.release_rows();
        self.edges.references = FxHashMap::default();
        self.core.release();
        for scope in &mut self.scopes {
            scope.release();
        }
        Ok(true)
    }

    pub fn heap(&self) -> Vec<(&'static str, usize)> {
        let facts = &self.core.facts;
        let mut kinds = [0usize; 10];
        kinds[9] = heap::vec(&facts.files);
        for f in &facts.files {
            for (total, size) in kinds.iter_mut().zip(heap::record(f)) {
                *total += size;
            }
        }
        let mut out: Vec<(&'static str, usize)> = heap::KINDS.into_iter().zip(kinds).collect();
        out.extend(self.core.heap());
        let scopes = heap::vec(&self.scopes) + self.scopes.iter().map(Scope::heap).sum::<usize>();
        out.push(("scopes", scopes + heap::map(&self.scope_of_file)));
        let edges = &self.edges;
        out.push(("edges.rows", heap::vec(&edges.rows)));
        out.push((
            "edges.references",
            heap::map(&edges.references) + edges.references.values().map(heap::vec).sum::<usize>(),
        ));
        out.push((
            "edges.via_attrs",
            heap::vec(&edges.via) + heap::vec(&edges.attrs),
        ));
        out.push(("edges.index", self.index.heap()));
        let symbols = heap::vec(&self.symbols.order)
            + heap::map(&self.symbols.at)
            + heap::map(&self.symbols.by_file)
            + self.symbols.by_file.values().map(heap::vec).sum::<usize>();
        out.push(("symbols", symbols));
        out
    }
}
