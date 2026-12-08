//! Module labels (D168): the values assignments, zones and providers give each
//! graph module, its registry and the exports that cover its path. Each module's labels are
//! computed once per run; a field's domain fills the modules no source labels.

use super::conflicts::{Conflict, conflict_key};
use super::env::Cx;
use super::glob::{Captures, ExportPaths, Glob, capture, fill, globs_matched};
use super::plan::{
    AssignPlan, ExportPlan, Plan, ProviderValuePlan, RegistryPlan, SetValue, SymbolMatchPlan,
    ZonesPlan,
};
use super::selector::Node;
use super::value::{Value, Zone};
use super::{NO_PLACE, Rules, place_of};
use crate::link::Link;
use rustc_hash::{FxHashMap, FxHashSet};

/// A field's type as labels read it.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum FieldKind {
    Set,
    Zone,
    Other,
}

pub struct Domain {
    pub everywhere: bool,
    pub globs: Vec<Glob>,
    pub selector: Option<Node>,
}

pub struct Field {
    pub name: String,
    pub kind: FieldKind,
    pub on_symbol: bool,
    pub provided: bool,
    pub domain: Option<Domain>,
}

/// One label value, or what a field reads where no source sets it.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub enum Cell {
    Unknown,
    None,
    Text(Box<str>),
    Bool(bool),
    Set(Vec<Box<str>>),
    /// A zone by its index in `Zones::infos`.
    Zone(u32),
}

/// One source's value for a field (`labels.Candidate`), its templates filled.
#[derive(Clone, PartialEq, Eq, Debug)]
pub enum Candidate {
    Text(String),
    Bool(bool),
    Items(Vec<String>),
    /// `str()` and `repr()` of any other value.
    Other(String, String),
}

impl Candidate {
    /// The candidate of a value a source sets on a field of `kind`, its templates filled from
    /// `captures` when it has any (a path assignment's): a set field reads a single value as a
    /// one-item set.
    pub fn of(
        value: &SetValue,
        captures: Option<&[(String, String)]>,
        kind: FieldKind,
    ) -> Candidate {
        let candidate = match value {
            SetValue::Text(text) => {
                Candidate::Text(captures.map_or_else(|| text.clone(), |found| fill(text, found)))
            }
            SetValue::Bool(flag) => Candidate::Bool(*flag),
            SetValue::Items(items) => Candidate::Items(items.clone()),
            SetValue::Other(text, repr) => Candidate::Other(text.clone(), repr.clone()),
        };
        match (kind, candidate) {
            (FieldKind::Set, Candidate::Text(text) | Candidate::Other(text, _)) => {
                Candidate::Items(vec![text])
            }
            (FieldKind::Set, Candidate::Bool(flag)) => {
                Candidate::Items(vec![Candidate::Bool(flag).text()])
            }
            (_, candidate) => candidate,
        }
    }

    /// What a conflict compares: two candidates with different keys disagree (`repr`).
    fn key(&self) -> (u8, &str) {
        match self {
            Candidate::Text(text) => (0, text),
            Candidate::Bool(true) => (1, "True"),
            Candidate::Bool(false) => (1, "False"),
            Candidate::Items(_) => (2, ""),
            Candidate::Other(_, repr) => (3, repr),
        }
    }

    /// `str()` of the value.
    fn text(&self) -> String {
        match self {
            Candidate::Text(text) | Candidate::Other(text, _) => text.clone(),
            Candidate::Bool(flag) => if *flag { "True" } else { "False" }.to_string(),
            Candidate::Items(items) => format!("{items:?}"),
        }
    }

    /// The value as a conflict's words name it, as (kind, text): "text" (Python writes its
    /// `repr`), "bool" or "repr" (the text is the `repr`).
    fn words(&self) -> (&'static str, String) {
        match self {
            Candidate::Text(text) => ("text", text.clone()),
            Candidate::Bool(_) => ("bool", self.text()),
            Candidate::Other(_, repr) => ("repr", repr.clone()),
            Candidate::Items(items) => (
                "repr",
                format!(
                    "[{}]",
                    items
                        .iter()
                        .map(|item| format!("'{item}'"))
                        .collect::<Vec<_>>()
                        .join(", ")
                ),
            ),
        }
    }
}

/// The config entry a candidate comes from, which `explain` and a conflict's words name.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Origin {
    /// An assignment, by place.
    Assign(usize),
    /// A zone, by place.
    Zone(usize),
    /// The default zone under a `within`, by place.
    Default(usize),
    /// A Python provider's value for a field on a graph module: (field, module).
    Provider(usize, u32),
    /// A provider's value `explain` was given, whose source it was given with.
    Given,
}

/// One source's value for a field: the candidate, whether it overrides, and where it comes from.
pub type Sourced = (Candidate, bool, Origin);

/// A value as Python reads it: (type, items). Types: unknown, none, text, bool (items "True" or
/// "False"), set, zone (the zone's name).
pub type Typed = (&'static str, Vec<String>);

/// One candidate of a conflict as its words name it: (kind, text, source); see `Candidate::words`.
pub type Part = (&'static str, String, String);

/// What one field's candidates decide, before a zone gets its code.
enum Decided {
    Set(Vec<Box<str>>),
    Zone(String),
    Bool(bool),
    Text(String),
}

/// What the candidates of one field settle to, with the source of the label.
pub enum Settled {
    None,
    Label(Typed, String),
    /// Two candidates set the field apart: each candidate of the pool.
    Apart(Vec<Part>),
}

fn compile_globs(patterns: &[String]) -> Result<Vec<Glob>, String> {
    patterns.iter().map(|pattern| Glob::new(pattern)).collect()
}

/// A module or symbol assignment, compiled.
pub struct Assign {
    matches: Vec<Glob>,
    excluded: Vec<Glob>,
    except_values: Vec<(String, Vec<String>)>,
    only_values: Vec<(String, Vec<String>)>,
    /// (field index, value) for each declared field it sets.
    sets: Vec<(usize, SetValue)>,
    pub overrides: bool,
    /// For a symbol assignment: the symbols it matches.
    pub symbols: Option<SymbolMatchPlan>,
    /// The entry as `explain` and a conflict name it.
    pub source: String,
}

impl Assign {
    fn new(plan: &AssignPlan, fields: &[Field]) -> Result<Assign, String> {
        let sets = plan
            .sets
            .iter()
            .filter_map(|(name, value)| {
                fields
                    .iter()
                    .position(|field| field.name == *name)
                    .map(|at| (at, value.clone()))
            })
            .collect();
        Ok(Assign {
            matches: compile_globs(&plan.matches)?,
            excluded: compile_globs(&plan.except_paths)?,
            except_values: plan.except_values.clone(),
            only_values: plan.only_values.clone(),
            sets,
            overrides: plan.overrides,
            symbols: plan.symbols.clone(),
            source: plan.source.clone(),
        })
    }

    /// The captures of the first `match` glob that matches and passes `except` and `only`
    /// (`PathAssignment.candidates`).
    fn captures(&self, path: &str) -> Option<Captures> {
        if self.excluded.iter().any(|glob| glob.is_match(path)) {
            return None;
        }
        for glob in &self.matches {
            let Some(captures) = glob.captures(path) else {
                continue;
            };
            let excepted = self.except_values.iter().any(|(name, values)| {
                capture(&captures, name).is_some_and(|value| values.iter().any(|v| v == value))
            });
            if excepted {
                continue;
            }
            let left_out = self.only_values.iter().any(|(name, values)| {
                capture(&captures, name).is_some_and(|value| !values.iter().any(|v| v == value))
            });
            if left_out {
                continue;
            }
            return Some(captures);
        }
        None
    }

    /// The values the assignment sets on one field.
    pub fn sets_of(&self, field: usize) -> impl Iterator<Item = &SetValue> {
        self.sets
            .iter()
            .filter(move |(at, _)| *at == field)
            .map(|(_, value)| value)
    }

    /// Per glob of `match`, then of `except_paths`, whether it matches one of `paths`.
    pub fn globs_matched(&self, paths: &[&str]) -> (Vec<bool>, Vec<bool>) {
        (
            globs_matched(&self.matches, paths),
            globs_matched(&self.excluded, paths),
        )
    }

    /// Whether a symbol assignment's `match` globs let a symbol at `path` through.
    pub fn allows(&self, path: Option<&str>) -> bool {
        self.matches.is_empty()
            || path.is_some_and(|path| self.matches.iter().any(|glob| glob.is_match(path)))
    }

    /// (field, candidate) for every field the assignment sets, templates filled from `captures`.
    pub fn candidates(
        &self,
        captures: &[(String, String)],
        fields: &[Field],
    ) -> Vec<(usize, Candidate)> {
        self.sets
            .iter()
            .map(|(field, value)| {
                (
                    *field,
                    Candidate::of(value, Some(captures), fields[*field].kind),
                )
            })
            .collect()
    }
}

pub struct ZoneDef {
    name: String,
    parent: String,
    globs: Vec<Glob>,
    overrides: bool,
    source: String,
}

/// [zones]: the zone tree, and where each zone applies.
pub struct Zones {
    within: Vec<(String, Glob)>,
    default: String,
    default_sources: Vec<String>,
    defs: Vec<ZoneDef>,
    /// Every zone name a label holds, with its ancestors.
    pub infos: Vec<Zone>,
    at: FxHashMap<String, u32>,
}

impl Zones {
    fn new(plan: &ZonesPlan) -> Result<Zones, String> {
        let within = plan
            .within
            .iter()
            .map(|root| Ok((root.clone(), Glob::new(&format!("{root}/**"))?)))
            .collect::<Result<Vec<_>, String>>()?;
        let defs = plan
            .zones
            .iter()
            .map(|zone| {
                Ok(ZoneDef {
                    name: zone.name.clone(),
                    parent: zone.parent.clone(),
                    globs: compile_globs(&zone.paths)?,
                    overrides: zone.overrides,
                    source: zone.source.clone(),
                })
            })
            .collect::<Result<Vec<_>, String>>()?;
        if plan.default_sources.len() != within.len() {
            return Err("a zones plan with a default source per `within`".to_string());
        }
        Ok(Zones {
            within,
            default: plan.default.clone(),
            default_sources: plan.default_sources.clone(),
            defs,
            infos: Vec::new(),
            at: FxHashMap::default(),
        })
    }

    /// Per zone, then per glob of its `paths`, whether it matches one of `paths` read inside a
    /// `within`.
    pub fn globs_matched(&self, paths: &[&str]) -> Vec<Vec<bool>> {
        let mut relative: Vec<&str> = Vec::new();
        for path in paths {
            for (within, inside) in &self.within {
                if let Some(root) = inside.captures(path) {
                    relative.push(path.get(fill(within, &root).len() + 1..).unwrap_or(""));
                }
            }
        }
        self.defs
            .iter()
            .map(|zone| globs_matched(&zone.globs, &relative))
            .collect()
    }

    /// The zone and its ancestors, nearest first (`ZoneTable.chain`).
    fn chain(&self, name: &str) -> Vec<String> {
        let mut out: Vec<String> = Vec::new();
        let mut current = name.to_string();
        while !current.is_empty() && !out.contains(&current) {
            out.push(current.clone());
            current = self
                .defs
                .iter()
                .find(|zone| zone.name == current)
                .map_or(String::new(), |zone| zone.parent.clone());
        }
        out
    }

    /// The index of a zone name a label already holds.
    pub fn code_of(&self, name: &str) -> Option<u32> {
        self.at.get(name).copied()
    }

    pub fn code(&mut self, name: &str) -> u32 {
        if let Some(&at) = self.at.get(name) {
            return at;
        }
        let at = self.infos.len() as u32;
        self.infos.push(Zone {
            name: name.to_string(),
            chain: self.chain(name),
        });
        self.at.insert(name.to_string(), at);
        at
    }

    /// The path's zone and where it comes from: None outside every
    /// `within`, and Err with the leaf zones' names when several match and none overrides, a
    /// conflict.
    fn of(&self, path: &str) -> Result<Option<(&str, Origin)>, Vec<String>> {
        for (place, (within, inside)) in self.within.iter().enumerate() {
            let Some(root) = inside.captures(path) else {
                continue;
            };
            let relative = path.get(fill(within, &root).len() + 1..).unwrap_or("");
            let matched: Vec<(usize, &ZoneDef)> = self
                .defs
                .iter()
                .enumerate()
                .filter(|(_, zone)| zone.globs.iter().any(|glob| glob.is_match(relative)))
                .collect();
            let ancestors: Vec<String> = matched
                .iter()
                .flat_map(|(_, zone)| self.chain(&zone.name).into_iter().skip(1))
                .collect();
            let leaves: Vec<(usize, &ZoneDef)> = matched
                .into_iter()
                .filter(|(_, zone)| !ancestors.contains(&zone.name))
                .collect();
            return match leaves.as_slice() {
                [] => Ok(Some((&self.default, Origin::Default(place)))),
                [(at, one)] => Ok(Some((&one.name, Origin::Zone(*at)))),
                several => {
                    let overriding: Vec<&(usize, &ZoneDef)> =
                        several.iter().filter(|(_, zone)| zone.overrides).collect();
                    match overriding.as_slice() {
                        [(at, one)] => Ok(Some((&one.name, Origin::Zone(*at)))),
                        _ => Err(several.iter().map(|(_, zone)| zone.name.clone()).collect()),
                    }
                }
            };
        }
        Ok(None)
    }
}

pub struct Registry {
    pub name: String,
    glob: Glob,
    loader_module: String,
    /// The callable that loads the files (`posthog.products.load_product_modules`).
    pub loader: String,
    /// The attribute the loader reads in each file.
    pub attribute: String,
    pub lifecycle: String,
}

impl Registry {
    fn new(plan: &RegistryPlan) -> Result<Registry, String> {
        Ok(Registry {
            name: plan.name.clone(),
            glob: Glob::new(&plan.module)?,
            loader_module: plan
                .loader
                .rsplit_once('.')
                .map_or(String::new(), |(head, _)| head.to_string()),
            loader: plan.loader.clone(),
            attribute: plan.attribute.clone(),
            lifecycle: plan.lifecycle.clone(),
        })
    }
}

pub struct Export {
    paths: ExportPaths,
    pub subclass_of: Vec<String>,
    pub symbols: Vec<String>,
    pub audience: Option<Node>,
}

impl Export {
    pub fn new(plan: &ExportPlan, audience: Option<Node>) -> Result<Export, String> {
        Ok(Export {
            paths: ExportPaths::new(&plan.within, &plan.paths)?,
            subclass_of: plan.subclass_of.clone(),
            symbols: plan.symbols.clone(),
            audience,
        })
    }

    /// The directory the export's `within` names for a path it covers (`ExportPaths.covered_root`).
    pub fn covered_root(&self, path: &str) -> Option<String> {
        self.paths.covered_root(path)
    }

    /// Per glob of `paths`, whether it matches one of `files` read inside `within`.
    pub fn globs_matched(&self, files: &[&str]) -> Vec<bool> {
        self.paths.globs_matched(files)
    }

    /// The directory the export's `within` names for any path inside it (`ExportPaths.within_root`).
    pub fn within_root(&self, path: &str) -> Option<String> {
        self.paths.within_root(path)
    }

    /// Whether the path lies inside the export's `within` and `paths`.
    fn covers(&self, path: &str) -> bool {
        self.paths.covers(path)
    }

    /// Whether the path lies inside the export's `within`: a module of the package it is a door of.
    pub fn holds(&self, path: &str) -> bool {
        self.paths.holds(path)
    }
}

/// A file name no glob spells (`labels.NAMESPACE_PROBE`): a namespace directory is labelled by
/// the path of a module file directly inside it.
pub const NAMESPACE_PROBE: &str = "\0.py";

/// A directory without `__init__.py` that holds graph modules (`labels.NamespaceDirectories`):
/// an edge can name one, and the path of a file directly inside it labels it.
pub struct Namespace {
    pub directory: String,
    /// The path that labels the directory: the probe file directly inside it.
    pub path: String,
    /// The places of the graph modules whose file lies directly inside the directory
    /// (`NamespaceDirectories.inside`).
    pub inside: Vec<u32>,
    /// Per field, the label that path's assignments and zones give; None where none does and for
    /// symbol and provider fields; unknown where two sources disagree or a module file directly
    /// inside the directory reads the field otherwise.
    pub labels: Vec<Option<Cell>>,
}

impl Namespace {
    /// What stands for the directory (`NamespaceDirectories.files`): each module file directly
    /// inside it, sorted, as `__init__.py` stands for a package; else the directory itself with a
    /// trailing slash. `path_of` gives a graph module's path by its place.
    pub fn files<'p>(&self, path_of: impl Fn(u32) -> &'p str) -> Vec<String> {
        let mut files: Vec<String> = self
            .inside
            .iter()
            .map(|&at| path_of(at).to_string())
            .collect();
        if files.is_empty() {
            return vec![format!("{}/", self.directory)];
        }
        files.sort();
        files
    }
}

/// The directories of a module's path, and where the module's first part sits among them, when
/// the path ends in the module's own parts (`a/b/c.py` or `a/b/c/__init__.py` for `a.b.c`)
/// (`NamespaceDirectories.directories`).
fn module_directories<'p>(module: &str, path: &'p str) -> Option<(Vec<&'p str>, usize)> {
    let (dir, name) = path.rsplit_once('/').unwrap_or(("", path));
    // `PurePosixPath.stem`: a suffix is the text from the last dot, which is neither first nor last.
    let stem = match name.rfind('.') {
        Some(dot) if dot > 0 && dot + 1 < name.len() => &name[..dot],
        _ => name,
    };
    let mut directories: Vec<&str> = dir.split('/').filter(|part| !part.is_empty()).collect();
    if stem != "__init__" {
        directories.push(stem);
    }
    let parts: Vec<&str> = module.split('.').collect();
    if directories.len() < parts.len()
        || directories[directories.len() - parts.len()..] != parts[..]
    {
        return None;
    }
    let root = directories.len() - parts.len();
    Some((directories, root))
}

/// The namespace directories of the graph's modules, by dotted name, and the names two modules
/// place in two directories, which are left out of the first.
pub fn namespace_paths(paths: &[&str], modules: &[&str]) -> (Vec<(String, String)>, Vec<String>) {
    let names: FxHashSet<&str> = modules.iter().copied().collect();
    let mut found: FxHashMap<String, String> = FxHashMap::default();
    let mut clashes: FxHashSet<String> = FxHashSet::default();
    for (path, module) in paths.iter().zip(modules) {
        let Some((directories, root)) = module_directories(module, path) else {
            continue;
        };
        // Each dotted parent is a prefix of the module: most are normal packages, so the
        // membership test comes before any text is built.
        for (end, (dot, _)) in module.match_indices('.').enumerate() {
            let name = &module[..dot];
            if names.contains(name) || clashes.contains(name) {
                continue;
            }
            let directory = directories[..=(root + end)].join("/");
            match found.get(name) {
                Some(seen) if *seen != directory => {
                    found.remove(name);
                    clashes.insert(name.to_string());
                }
                Some(_) => {}
                None => {
                    found.insert(name.to_string(), directory);
                }
            }
        }
    }
    let mut out: Vec<(String, String)> = found.into_iter().collect();
    out.sort();
    (out, clashes.into_iter().collect())
}

/// Two sources set a label apart: what `Labels::resolve` gives instead of a label.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Apart;

/// The label tables of one run: per graph module, each field's label (None where no source
/// sets it), its registry and the exports covering its path.
pub struct Labels {
    pub fields: Vec<Field>,
    pub assigns: Vec<Assign>,
    pub zones: Zones,
    pub registries: Vec<Registry>,
    /// `labels[field][module]`: the label sources give the module.
    pub labels: Vec<Vec<Option<Cell>>>,
    pub registry_of: Vec<Option<u16>>,
    pub exports_of: Vec<u64>,
    /// Per module, whether an export's `within` holds its path (`door`).
    pub door_of: Vec<bool>,
    /// Fields whose provider failed.
    pub failed: Vec<bool>,
    /// Fields the plan sent a provider's values for.
    pub columns: Vec<bool>,
    /// `provided[field][module]`: what a Python provider gives the module, for the fields the
    /// plan sent values for; empty for every other field.
    pub provided: Vec<Vec<Option<ProviderValuePlan>>>,
    /// (module, field) where two sources set a module's field apart, with no field where two
    /// leaf zones claim its path: config errors found before any rule runs.
    pub conflicts: Vec<(u32, Option<usize>)>,
    /// Per module, whether a provider's value disagrees with another source on one of the
    /// module's provider-set fields: met where something reads a provider column of the module.
    pub provider_conflicts: Vec<bool>,
    /// The namespace directories by dotted name.
    pub namespaces: FxHashMap<Box<str>, Namespace>,
    /// The dotted names two graph modules place in two directories (`NamespaceDirectories.clashes`).
    pub namespace_clashes: FxHashSet<Box<str>>,
}

/// The most exports a run reads: one bit each.
const MAX_EXPORTS: usize = 64;

impl Labels {
    /// The label tables of a config with no module labelled yet.
    pub fn compile(
        fields: Vec<Field>,
        assigns: &[AssignPlan],
        zones: &ZonesPlan,
        registries: &[RegistryPlan],
        failed: &[String],
        count: usize,
    ) -> Result<Labels, String> {
        let assigns = assigns
            .iter()
            .map(|assign| Assign::new(assign, &fields))
            .collect::<Result<Vec<_>, String>>()?;
        let registries = registries
            .iter()
            .map(Registry::new)
            .collect::<Result<Vec<_>, String>>()?;
        let failed: Vec<bool> = fields
            .iter()
            .map(|field| failed.contains(&field.name))
            .collect();
        Ok(Labels {
            labels: vec![Vec::with_capacity(count); fields.len()],
            columns: vec![false; fields.len()],
            provided: vec![Vec::new(); fields.len()],
            fields,
            assigns,
            zones: Zones::new(zones)?,
            registries,
            registry_of: Vec::with_capacity(count),
            exports_of: Vec::with_capacity(count),
            door_of: Vec::with_capacity(count),
            failed,
            conflicts: Vec::new(),
            provider_conflicts: vec![false; count],
            namespaces: FxHashMap::default(),
            namespace_clashes: FxHashSet::default(),
        })
    }

    pub fn new(
        plan: &Plan,
        fields: Vec<Field>,
        paths: &[&str],
        modules: &[&str],
        exports: &[Export],
    ) -> Result<Labels, String> {
        if exports.len() > MAX_EXPORTS {
            return Err(format!(
                "{} exports; the evaluator reads at most {MAX_EXPORTS}",
                exports.len()
            ));
        }
        let mut out = Labels::compile(
            fields,
            &plan.assigns,
            &plan.zones,
            &plan.registries,
            &plan.failed,
            paths.len(),
        )?;
        for (at, (path, module)) in paths.iter().zip(modules).enumerate() {
            out.label_module(at as u32, path, module, exports);
        }
        let (directories, clashes) = namespace_paths(paths, modules);
        out.namespace_clashes = clashes.into_iter().map(String::into_boxed_str).collect();
        let mut inside: FxHashMap<&str, Vec<u32>> = FxHashMap::default();
        for (_, directory) in &directories {
            inside.insert(directory.as_str(), Vec::new());
        }
        for (at, path) in paths.iter().enumerate() {
            let parent = path.rsplit_once('/').map_or("", |(parent, _)| parent);
            if let Some(found) = inside.get_mut(parent) {
                found.push(at as u32);
            }
        }
        for (name, directory) in &directories {
            let path = format!("{directory}/{NAMESPACE_PROBE}");
            let found = &inside[directory.as_str()];
            let labels = out.label_namespace(&path, found);
            out.namespaces.insert(
                name.as_str().into(),
                Namespace {
                    directory: directory.clone(),
                    path,
                    inside: found.clone(),
                    labels,
                },
            );
        }
        out.fill_provided(plan, paths)?;
        Ok(out)
    }

    /// What assignments and zones say about one path, each candidate with its origin, and the
    /// leaf zones' names when two or more claim it.
    pub fn path_candidates(&self, path: &str) -> (Vec<Vec<Sourced>>, Option<Vec<String>>) {
        let mut collected: Vec<Vec<Sourced>> = vec![Vec::new(); self.fields.len()];
        for (place, assign) in self.assigns.iter().enumerate() {
            if assign.symbols.is_some() {
                continue;
            }
            let Some(captures) = assign.captures(path) else {
                continue;
            };
            for (field, candidate) in assign.candidates(&captures, &self.fields) {
                collected[field].push((candidate, assign.overrides, Origin::Assign(place)));
            }
        }
        let mut zone_conflict = None;
        if self
            .fields
            .iter()
            .any(|field| field.kind == FieldKind::Zone)
        {
            match self.zones.of(path) {
                Ok(Some((zone, origin))) => {
                    for (at, field) in self.fields.iter().enumerate() {
                        if field.kind == FieldKind::Zone {
                            collected[at].push((Candidate::Text(zone.to_string()), false, origin));
                        }
                    }
                }
                Ok(None) => {}
                Err(leaves) => zone_conflict = Some(leaves),
            }
        }
        (collected, zone_conflict)
    }

    /// A namespace directory's labels: those of `path`, a file
    /// directly inside it. A field two sources set apart, or that one of the module files
    /// directly inside (`inside`) reads otherwise, is unknown; nothing is recorded as a conflict.
    fn label_namespace(&mut self, path: &str, inside: &[u32]) -> Vec<Option<Cell>> {
        let (collected, zone_conflict) = self.path_candidates(path);
        let mut out = Vec::with_capacity(collected.len());
        for (at, candidates) in collected.iter().enumerate() {
            let field = &self.fields[at];
            if field.provided || field.on_symbol {
                out.push(None);
                continue;
            }
            let zone = field.kind == FieldKind::Zone;
            let label = match self.resolve(at, candidates) {
                Ok(_) if zone && zone_conflict.is_some() => Some(Cell::Unknown),
                Ok(label) => label,
                Err(Apart) => Some(Cell::Unknown),
            };
            let apart = inside
                .iter()
                .any(|&module| self.labels[at][module as usize] != label);
            out.push(if apart { Some(Cell::Unknown) } else { label });
        }
        out
    }

    /// One module's labels, its registry, its exports and whether it is in
    /// a door package.
    fn label_module(&mut self, module_at: u32, path: &str, module: &str, exports: &[Export]) {
        let (collected, zone_conflict) = self.path_candidates(path);
        if zone_conflict.is_some() {
            self.conflicts.push((module_at, None));
        }
        for (at, candidates) in collected.iter().enumerate() {
            let field = &self.fields[at];
            let (provided, on_symbol) = (field.provided, field.on_symbol);
            let label = if provided {
                None
            } else if let Ok(label) = self.resolve(at, candidates) {
                label
            } else {
                self.conflicts.push((module_at, Some(at)));
                None
            };
            // A module assignment that sets a symbol field labels no symbol, but its
            // conflicts are config errors all the same.
            self.labels[at].push(if on_symbol { None } else { label });
        }
        let registry = self
            .registries
            .iter()
            .position(|registry| registry.glob.is_match(path) || registry.loader_module == module)
            .map(|at| at as u16);
        self.registry_of.push(registry);
        let mut bits = 0u64;
        for (at, export) in exports.iter().enumerate() {
            if export.covers(path) {
                bits |= 1 << at;
            }
        }
        self.exports_of.push(bits);
        self.door_of
            .push(exports.iter().any(|export| export.holds(path)));
    }

    /// The overriding candidates when any override, else all: the ones that must agree.
    fn pool(candidates: &[Sourced]) -> Vec<&Sourced> {
        let overriding: Vec<&Sourced> = candidates
            .iter()
            .filter(|(_, overrides, _)| *overrides)
            .collect();
        if overriding.is_empty() {
            candidates.iter().collect()
        } else {
            overriding
        }
    }

    /// What one field's candidates decide: a set field unions them; otherwise
    /// the overriding ones win, and two that differ are a conflict (Err).
    fn decide(&self, field: usize, candidates: &[Sourced]) -> Result<Option<Decided>, Apart> {
        if candidates.is_empty() {
            return Ok(None);
        }
        let kind = self.fields[field].kind;
        if kind == FieldKind::Set {
            let mut items: Vec<Box<str>> = Vec::new();
            for (candidate, _, _) in candidates {
                match candidate {
                    Candidate::Items(found) => {
                        items.extend(found.iter().map(|item| item.as_str().into()));
                    }
                    other => items.push(other.text().into()),
                }
            }
            items.sort();
            items.dedup();
            return Ok(Some(Decided::Set(items)));
        }
        let pool = Self::pool(candidates);
        if pool
            .iter()
            .any(|(candidate, _, _)| candidate.key() != pool[0].0.key())
        {
            return Err(Apart);
        }
        Ok(Some(match (kind, &pool[0].0) {
            (FieldKind::Zone, candidate) => Decided::Zone(candidate.text()),
            (_, Candidate::Bool(flag)) => Decided::Bool(*flag),
            (_, candidate) => Decided::Text(candidate.text()),
        }))
    }

    /// The label of one field from its candidates, or `Apart` where two set it apart.
    pub fn resolve(&mut self, field: usize, candidates: &[Sourced]) -> Result<Option<Cell>, Apart> {
        Ok(self
            .decide(field, candidates)?
            .map(|decided| match decided {
                Decided::Set(items) => Cell::Set(items),
                Decided::Zone(name) => Cell::Zone(self.zones.code(&name)),
                Decided::Bool(flag) => Cell::Bool(flag),
                Decided::Text(text) => Cell::Text(text.into()),
            }))
    }

    /// The config entry an origin names, as `explain` and a conflict name it; `given` is the
    /// source of a value `explain` was given.
    pub fn source<'s>(&'s self, origin: Origin, given: &'s str) -> &'s str {
        match origin {
            Origin::Given => given,
            Origin::Assign(at) => &self.assigns[at].source,
            Origin::Zone(at) => &self.zones.defs[at].source,
            Origin::Default(at) => &self.zones.default_sources[at],
            Origin::Provider(field, module) => self.provided[field]
                .get(module as usize)
                .and_then(Option::as_ref)
                .map_or("", |found| found.source.as_str()),
        }
    }

    /// `decide` with the source of the label (`Label.source`): a set's sources joined by "; ",
    /// else the first of the pool's; or each candidate of the pool, worded, when they disagree.
    pub fn settle(&self, field: usize, candidates: &[Sourced], given: &str) -> Settled {
        match self.decide(field, candidates) {
            Ok(None) => Settled::None,
            Ok(Some(decided)) => {
                let source = if self.fields[field].kind == FieldKind::Set {
                    candidates
                        .iter()
                        .map(|(_, _, origin)| self.source(*origin, given))
                        .collect::<Vec<_>>()
                        .join("; ")
                } else {
                    self.source(Self::pool(candidates)[0].2, given).to_string()
                };
                let typed = match decided {
                    Decided::Set(items) => ("set", items.iter().map(ToString::to_string).collect()),
                    Decided::Zone(name) => ("zone", vec![name]),
                    Decided::Bool(flag) => {
                        ("bool", vec![if flag { "True" } else { "False" }.into()])
                    }
                    Decided::Text(text) => ("text", vec![text]),
                };
                Settled::Label(typed, source)
            }
            Err(Apart) => Settled::Apart(
                Self::pool(candidates)
                    .into_iter()
                    .map(|(candidate, _, origin)| {
                        let (kind, text) = candidate.words();
                        (kind, text, self.source(*origin, given).to_string())
                    })
                    .collect(),
            ),
        }
    }

    /// The candidate a Python provider gives module `at` for `field`, if the plan sent one.
    fn provider_candidate(&self, field: usize, at: u32) -> Option<Sourced> {
        let found = self.provided[field].get(at as usize)?.as_ref()?;
        let candidate = Candidate::of(&found.value, None, self.fields[field].kind);
        Some((candidate, false, Origin::Provider(field, at)))
    }

    /// Every candidate of a provider-set field on graph module `at` at `path`: assignments and
    /// zones, then the provider's value.
    pub fn provided_candidates(&self, field: usize, at: u32, path: &str) -> Vec<Sourced> {
        let (mut collected, _) = self.path_candidates(path);
        let mut out = std::mem::take(&mut collected[field]);
        out.extend(self.provider_candidate(field, at));
        out
    }

    /// The provider-set fields of the plan's values, labelled on every graph module from those
    /// values and the module's assignments and zones. A module where they disagree on any such
    /// field has a provider conflict, met where something reads one of them.
    fn fill_provided(&mut self, plan: &Plan, paths: &[&str]) -> Result<(), String> {
        for provided in &plan.provided {
            let Some(at) = self
                .fields
                .iter()
                .position(|field| field.name == provided.field && field.provided)
            else {
                return Err(format!(
                    "provider values for {}, which no provider sets",
                    provided.field
                ));
            };
            if provided.values.len() != paths.len() {
                return Err(format!(
                    "the provider values of {} have a value per module of another graph",
                    provided.field
                ));
            }
            self.provided[at].clone_from(&provided.values);
            self.columns[at] = true;
        }
        let sent: Vec<usize> = (0..self.fields.len())
            .filter(|&at| self.columns[at])
            .collect();
        if sent.is_empty() {
            return Ok(());
        }
        for (module, path) in paths.iter().enumerate() {
            let module = module as u32;
            let (mut collected, _) = self.path_candidates(path);
            for &field in &sent {
                let mut candidates = std::mem::take(&mut collected[field]);
                candidates.extend(self.provider_candidate(field, module));
                let label = self.resolve(field, &candidates).unwrap_or_else(|Apart| {
                    self.provider_conflicts[module as usize] = true;
                    None
                });
                self.labels[field][module as usize] = if self.fields[field].on_symbol {
                    None
                } else {
                    label
                };
            }
        }
        Ok(())
    }

    /// A label as Python reads it.
    pub fn typed(&self, cell: &Cell) -> Typed {
        match cell {
            Cell::Unknown => ("unknown", Vec::new()),
            Cell::None => ("none", Vec::new()),
            Cell::Text(text) => ("text", vec![text.to_string()]),
            Cell::Bool(flag) => ("bool", vec![if *flag { "True" } else { "False" }.into()]),
            Cell::Set(items) => ("set", items.iter().map(ToString::to_string).collect()),
            Cell::Zone(code) => ("zone", vec![self.zones.infos[*code as usize].name.clone()]),
        }
    }
}

impl Rules {
    /// (field, module) of every provider-set module field on a module whose provider labels
    /// are set two ways: reading any of them reads all of the module's.
    pub(super) fn provider_reads(&self) -> FxHashSet<(usize, u32)> {
        let labels = &self.labels;
        let mut out = FxHashSet::default();
        for (at, _) in labels
            .provider_conflicts
            .iter()
            .enumerate()
            .filter(|(_, set)| **set)
        {
            for (field, spec) in labels.fields.iter().enumerate() {
                if spec.provided && !spec.on_symbol {
                    out.insert((field, at as u32));
                }
            }
        }
        out
    }

    /// `values` of every module field: the label, else unknown where
    /// the provider failed, else what the domain says. A value whose domain read provider labels
    /// that are set two ways is tainted: reading it meets that conflict, since the domain is read
    /// only when the value is.
    pub(super) fn module_values(&mut self, link: &Link) -> Vec<Vec<Cell>> {
        let cx = Cx { link, rules: self };
        let count = self.modules.len();
        let mut out = Vec::with_capacity(self.labels.fields.len());
        let mut tainted = Vec::new();
        for (field, spec) in self.labels.fields.iter().enumerate() {
            if spec.on_symbol {
                out.push(Vec::new());
                continue;
            }
            let column = (0..count as u32)
                .map(|at| match &self.labels.labels[field][at as usize] {
                    Some(label) => label.clone(),
                    None if self.labels.failed[field] => Cell::Unknown,
                    None => {
                        let module = Some(self.modules[at as usize]);
                        let (value, read) = cx.domain_value_read(field, module, Some(at), None);
                        if read {
                            tainted.push((field, at));
                        }
                        match value {
                            Value::Unknown => Cell::Unknown,
                            _ => Cell::None,
                        }
                    }
                })
                .collect();
            out.push(column);
        }
        self.tainted.extend(tainted);
        out
    }

    /// The label symbol assignments give a symbol's field, as a value.
    /// Their values are fixed: a symbol assignment fills no template.
    pub fn symbol_label<'a>(
        &'a self,
        link: &Link,
        symbol: &str,
        field: usize,
    ) -> Option<Value<'a>> {
        if self.symbol_assigns.is_empty() || symbol.is_empty() {
            return None;
        }
        let cx = Cx { link, rules: self };
        let path = cx
            .module_of_symbol(symbol)
            .map(|(_, at)| self.module_path(link, at));
        let mut candidates: Vec<(&'a SetValue, bool)> = Vec::new();
        for &at in &self.symbol_assigns {
            let assign = &self.labels.assigns[at];
            if self.symbol_matches(link, assign, symbol, path) {
                candidates.extend(assign.sets_of(field).map(|value| (value, assign.overrides)));
            }
        }
        if candidates.is_empty() {
            return None;
        }
        let spec = &self.labels.fields[field];
        if spec.kind == FieldKind::Set {
            let mut items: Vec<&'a str> = Vec::new();
            for (value, _) in &candidates {
                match value {
                    SetValue::Items(found) => items.extend(found.iter().map(String::as_str)),
                    SetValue::Text(text) | SetValue::Other(text, _) => items.push(text),
                    SetValue::Bool(flag) => items.push(if *flag { "True" } else { "False" }),
                }
            }
            items.sort_unstable();
            items.dedup();
            return Some(Value::Set(items));
        }
        let overriding: Vec<&SetValue> = candidates
            .iter()
            .filter(|(_, overrides)| *overrides)
            .map(|(value, _)| *value)
            .collect();
        let pool: Vec<&SetValue> = if overriding.is_empty() {
            candidates.iter().map(|(value, _)| *value).collect()
        } else {
            overriding
        };
        if pool
            .iter()
            .any(|value| conflict_key(value) != conflict_key(pool[0]))
        {
            self.meet(Conflict::Symbol(symbol.to_string(), field));
            return None;
        }
        let text: &'a str = match pool[0] {
            SetValue::Bool(flag) if spec.kind != FieldKind::Zone => {
                return Some(Value::Bool(*flag));
            }
            SetValue::Bool(flag) => {
                if *flag {
                    "True"
                } else {
                    "False"
                }
            }
            SetValue::Text(text) | SetValue::Other(text, _) => text,
            SetValue::Items(_) => return Some(Value::Unknown),
        };
        if spec.kind == FieldKind::Zone {
            let code = self.labels.zones.code_of(text)?;
            return Some(Value::Zone(&self.labels.zones.infos[code as usize]));
        }
        Some(Value::text(text))
    }

    /// Whether a symbol assignment's `symbols` spec matches a symbol.
    pub fn symbol_matches(
        &self,
        link: &Link,
        assign: &Assign,
        symbol: &str,
        path: Option<&str>,
    ) -> bool {
        let Some(SymbolMatchPlan {
            decorated_by,
            subclass_of,
            names,
        }) = &assign.symbols
        else {
            return false;
        };
        if !names.is_empty() && !names.iter().any(|name| name == symbol) {
            return false;
        }
        if !assign.allows(path) {
            return false;
        }
        if !decorated_by.is_empty() {
            let decorators = self.facts.decorators(link, symbol);
            if !decorated_by
                .iter()
                .any(|name| decorators.contains(&name.as_str()))
            {
                return false;
            }
        }
        if !subclass_of.is_empty() {
            let (ancestors, _) = self.facts.ancestors(link, symbol);
            if !subclass_of
                .iter()
                .any(|name| ancestors.contains(name.as_str()))
            {
                return false;
            }
        }
        true
    }

    /// A module field's value on every graph module, for Python to read
    /// instead of labelling each module again: the distinct values, and each module's place
    /// among them. A module whose value reads provider labels set two ways has `NO_PLACE`:
    /// Python reads that one itself, so the conflict is met where the value is read.
    pub fn value_column(&self, name: &str) -> Result<(Vec<&Cell>, Vec<u32>), String> {
        let field = self
            .labels
            .fields
            .iter()
            .position(|field| field.name == name && !field.on_symbol)
            .ok_or_else(|| format!("no module field {name}"))?;
        let mut distinct: Vec<&Cell> = Vec::new();
        let mut places: FxHashMap<&Cell, u32> = FxHashMap::default();
        let mut codes = Vec::with_capacity(self.values[field].len());
        for (at, cell) in self.values[field].iter().enumerate() {
            if self.tainted.contains(&(field, at as u32)) {
                codes.push(NO_PLACE);
                continue;
            }
            codes.push(place_of(&mut places, &mut distinct, cell));
        }
        Ok((distinct, codes))
    }

    /// Each graph module's registry, by its place in the plan's registries; `NO_PLACE` where
    /// none holds the module.
    pub fn registry_column(&self) -> Vec<u32> {
        self.labels
            .registry_of
            .iter()
            .map(|found| found.map_or(NO_PLACE, u32::from))
            .collect()
    }
}
