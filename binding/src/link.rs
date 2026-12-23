//! Building a link, the snapshot's records, and edges as tuples.

use crate::blobs::{Blob, BlobRequest, BlobStats, Watch, configs, load, load_into};
use crate::{HitTuple, Pair, ids_bytes, ids_from};
use hoglint_facts::ExtractConfig;
use hoglint_facts::hex;
use hoglint_facts::link::facts::decode_lines;
use hoglint_facts::link::intern::{Interner, Sid};
use hoglint_facts::link::packs::Refinements;
use hoglint_facts::link::packs::django::shapes::Vocabulary;
use hoglint_facts::link::packs::refined::{Field, RefinedFields};
use hoglint_facts::link::paths::ModuleNamer;
use hoglint_facts::link::produce::NO_FILE;
use hoglint_facts::link::resolve::{Binding, Ent, HitId};
use hoglint_facts::link::rules::producers::{Base, Journal};
use hoglint_facts::link::rules::symbols::page::FocusSymbols;
use hoglint_facts::link::scope::{Lookup, Res};
use hoglint_facts::link::surface::sorted_names;
use hoglint_facts::link::trace::detailed_interface;
use hoglint_facts::link::{ClassFact, Link as CoreLink, LinkConfig, NewPackRow};
use pyo3::exceptions::{PyKeyError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyList, PyString, PyTuple};
use rustc_hash::{FxHashMap, FxHashSet};
use std::collections::HashMap;
use std::path::Path;

/// A linked snapshot, (cache hits, files extracted), each record's fact cache key, and the
/// working tree files that changed during the run.
type Loaded = (CoreLink, (usize, usize), Vec<Option<String>>, Vec<String>);

/// The first of the fields a batch of refinements would set apart, for Python to word:
/// (how many fields conflict, the field, the edge id, the producer that set it or None for an
/// attr the edge has, the value there).
type ConflictRow = (usize, String, u32, Option<String>, String);

/// The module index as `Link.module_index` hands it out: the modules with a file, the module
/// name of each file, the stubs next to a `.py`, and the first-party heads.
type ModuleListing = (
    Vec<(String, String, bool, bool)>,
    Vec<(String, String)>,
    Vec<(String, String)>,
    Vec<String>,
);

type ShapeRow = (String, String, Vec<(String, String)>);

type SiteImage = (
    String,
    std::collections::BTreeSet<Pair>,
    std::collections::BTreeMap<String, String>,
);

/// The current snapshot owns every id. Only text crosses a tree boundary.
#[pyclass(module = "hoglint_native", unsendable)]
struct UseSites {
    cached: Vec<u8>,
    #[pyo3(get)]
    reused: usize,
    rows: FxHashMap<u32, Vec<u32>>,
    digests: Vec<(u32, String)>,
}

#[pymethods]
impl UseSites {
    fn cached<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.cached)
    }
    fn inputs(&self) -> Vec<(u32, String)> {
        self.digests.clone()
    }
}

/// Refinements a link producer judged and has not applied, and the files it could not read.
/// Its rows stay in Rust: Python holds one object per batch.
#[pyclass(module = "hoglint_native", unsendable)]
pub(crate) struct Staged {
    pub(crate) refinements: Refinements,
    pub(crate) failed: Vec<(u32, String)>,
}

#[pymethods]
impl Staged {
    fn __len__(&self) -> usize {
        self.refinements.len()
    }

    /// The files whose uses the producer could not read, in the producer's order, as (file id,
    /// failure text): the text names the error as Python would, `ExceptionClass: message`.
    fn failed(&self) -> Vec<(u32, String)> {
        self.failed.clone()
    }
}

type ScopePlan = (bool, Vec<u32>, Vec<u32>, Vec<Vec<u32>>, Vec<u32>);

/// One linked snapshot: facts, module index, resolver state and the core edges.
#[pyclass(module = "hoglint_native", unsendable)]
pub(crate) struct Link {
    pub(crate) contributions: Option<(Base, Journal)>,
    pub(crate) calls: FxHashMap<String, crate::queries::CallRows>,
    pending: Option<(BlobRequest, bool)>,
    headers: Option<Headers>,
    pub(crate) limits: Option<Vec<u8>>,
    pub(crate) view_delta: Option<Vec<(String, Vec<u8>)>>,
    before_pack: usize,
    discovery_source: Option<BlobRequest>,
    discovery_batch: usize,
    attached: (usize, usize),
    pub(crate) queries: crate::answers::discovery::Directory,
    pub(crate) inner: CoreLink,
    pub(crate) file_of: FxHashMap<String, u32>,
    /// The fact cache key of each record (`BlobStats::keys`); None for JSONL input.
    pub(crate) keys: Vec<Option<String>>,
    /// Working tree files that changed while the run read them (`BlobStats::drifted`).
    pub(crate) drifted: Vec<String>,
    /// `from` import rows by imported name, built on the first `import_rows_named`.
    pub(crate) import_names: Option<FxHashMap<Sid, Vec<(u32, u32)>>>,
    /// The patterns of the registered mention words (`words`), by id; None for no words.
    pub(crate) patterns: Vec<Option<regex::Regex>>,
    /// Per pattern, whether it matched each interned string it met (`mentions`).
    pub(crate) matched: Vec<FxHashMap<Sid, bool>>,
    /// The worker threads the link was built with (0: every core); rule evaluation takes them.
    pub(crate) threads: usize,
    /// What each pack producer set on each edge it refined, for the sink's conflict check.
    pub(crate) refined: RefinedFields,
    /// The modules whose views the last `install_views` installed, None for every module (a
    /// focused check installs only what its edges read, hoglint/focused/link.py).
    pub(crate) installed: Option<FxHashSet<Sid>>,
    /// The focused index's symbol page, opened over the selection's rows (`focus_symbols`),
    /// until `Rules.focused` takes it.
    pub(crate) focus_symbols: Option<FocusSymbols>,
}

// Only exceptional statuses need a payload. External input keys
// pin the files the repo's blob directory cannot certify.
type Exceptions = std::collections::BTreeMap<String, Option<String>>;
type Headers = (Exceptions, [u8; 32]);
fn external_digest(link: &CoreLink, keys: &[Option<String>]) -> [u8; 32] {
    use sha2::{Digest, Sha256};
    let mut sha = Sha256::new();
    for (i, key) in keys.iter().enumerate() {
        if link.core.index.site[i] {
            sha.update(link.core.facts.files[i].path.as_bytes());
            sha.update([0]);
            sha.update(key.as_deref().unwrap_or("").as_bytes());
            sha.update([0]);
        }
    }
    sha.finalize().into()
}
pub(crate) fn headers(link: &CoreLink, keys: &[Option<String>]) -> Result<Vec<u8>, String> {
    let mut exceptions = Exceptions::new();
    for file in &link.core.facts.files {
        let status = file.status_field();
        if status.as_deref() != Some("ok") {
            exceptions.insert(file.path.to_string(), status);
        }
    }
    serde_json::to_vec(&(exceptions, external_digest(link, keys))).map_err(|e| e.to_string())
}
impl Link {
    /// A pool of the threads the link was built with.
    pub(crate) fn pool(&self) -> PyResult<std::sync::Arc<rayon::ThreadPool>> {
        crate::shared_pool(self.threads).map_err(crate::invalid)
    }

    pub(crate) fn sparse(&self) -> bool {
        self.headers.is_some()
    }
    pub(crate) fn current_headers(&self) -> PyResult<Vec<u8>> {
        if let Some(data) = &self.headers {
            serde_json::to_vec(data).map_err(crate::invalid)
        } else {
            headers(&self.inner, &self.keys).map_err(PyValueError::new_err)
        }
    }
    fn attach_metadata(&mut self, request: &BlobRequest, data: &[u8]) -> Result<(), String> {
        let (mut exceptions, external): Headers =
            serde_json::from_slice(data).map_err(|e| e.to_string())?;
        let keys = crate::blobs::snapshot_keys(request);
        let facts = &self.inner.core.facts;
        if keys.len() != facts.files.len()
            || external != external_digest(&self.inner, &keys)
            || self
                .keys
                .iter()
                .zip(&keys)
                .any(|(old, key)| old.is_some() && old != key)
        {
            return Err("metadata drift".into());
        }
        self.keys = keys;
        let mut current = Exceptions::new();
        for f in &facts.files {
            if f.pending() {
                if let Some(status) = exceptions.remove(f.path.as_ref()) {
                    current.insert(f.path.to_string(), status);
                }
            } else {
                let status = f.status_field();
                if status.as_deref() != Some("ok") {
                    current.insert(f.path.to_string(), status);
                }
            }
        }
        self.headers = Some((current, external));
        self.before_pack = facts.consumer_reads().0;
        self.inner.finish_consumers();
        Ok(())
    }

    /// Full discovery after an inventory or target change explicitly
    /// requests many files. Read candidates together, leaving all other
    /// lazy resolution and individual raw-field reads demand-driven.
    pub(crate) fn seed_discovery(&mut self, owners: &[usize], class: bool) -> PyResult<()> {
        let facts = &self.inner.core.facts;
        let paths = owners
            .iter()
            .filter_map(|&i| self.queries.candidate(&self.inner, i, class))
            .map(|i| facts.files[i as usize].path.to_string())
            .collect();
        self.prefetch_queries(paths)
    }
}
#[pymethods]
impl Link {
    fn check_consumers(&self) -> PyResult<()> {
        if self.sparse() {
            self.inner
                .core
                .facts
                .fetched()
                .map_err(PyValueError::new_err)?;
        }
        Ok(())
    }

    pub(crate) fn prefetch_queries(
        &mut self,
        paths: std::collections::BTreeSet<String>,
    ) -> PyResult<()> {
        let Some(request) = &self.discovery_source else {
            return Ok(());
        };
        let facts = &self.inner.core.facts;
        let Some((ids, it)) = facts.late_batch(&paths) else {
            return Ok(());
        };
        let batch = selected(request, &ids.iter().copied().collect());
        let (_, mut data, stats) = load_into(&batch, Some(it)).map_err(PyValueError::new_err)?;
        if !stats.drifted.is_empty()
            || data.files.len() != ids.len()
            || stats.keys.len() != ids.len()
            || ids
                .iter()
                .zip(&stats.keys)
                .any(|(&i, key)| self.keys[i] != *key)
        {
            return Err(PyValueError::new_err("unstable discovery inputs"));
        }
        self.discovery_batch += ids.len();
        data.release_reader();
        for (i, file) in ids.into_iter().zip(data.files) {
            facts.seed_late(i, file).map_err(PyValueError::new_err)?;
        }
        Ok(())
    }
}

impl Link {
    pub(crate) fn writable(&self, what: &str) -> PyResult<()> {
        self.inner.writable(what).map_err(PyValueError::new_err)
    }

    /// One key of a record as JSON text. The path and the status come from the link's own
    /// record, so the many reads of a file's status read no record text.
    pub(crate) fn raw_value(&self, file: usize, key: &str) -> PyResult<Option<Vec<u8>>> {
        let facts = &self.inner.core.facts;
        let record = &facts.files[file];
        if key == "path" {
            return Ok(serde_json::to_vec(&*record.path).ok());
        }
        if key == "status" && record.keys.iter().any(|(name, _)| &**name == "status") {
            return Ok(serde_json::to_vec(&*record.status).ok());
        }
        facts.raw(file, key).map_err(PyValueError::new_err)
    }

    pub(crate) fn pair(&self, e: Ent) -> Pair {
        let it = &self.inner.core.it;
        (it.s(e.m).to_string(), it.s(e.s).to_string())
    }

    pub(crate) fn hit(&self, hit: Option<HitId>) -> Option<HitTuple> {
        let hit = hit?;
        let core = &self.inner.core;
        let chain = core.chain(hit).iter().map(|&e| self.pair(e)).collect();
        Some((core.kind(hit).name(), chain))
    }

    pub(crate) fn lookup(&self, found: Lookup) -> (String, Option<HitTuple>, bool) {
        (
            self.inner.core.it.s(found.surface).to_string(),
            self.hit(found.hit),
            found.local,
        )
    }

    pub(crate) fn ent(&mut self, module: &str, symbol: &str) -> Ent {
        let it = &mut self.inner.core.it;
        Ent {
            m: it.intern(module),
            s: it.intern(symbol),
        }
    }

    /// The entity a lookup names, if the link knows both names: a lookup interns nothing, and
    /// a name the link lacks matches no edge.
    pub(crate) fn known_ent(&self, module: &str, symbol: &str) -> Option<Ent> {
        let it = &self.inner.core.it;
        Some(Ent {
            m: it.get(module)?,
            s: it.get(symbol)?,
        })
    }

    pub(crate) fn sid(&mut self, text: &str) -> Sid {
        self.inner.core.it.intern(text)
    }

    /// Raises once the link released its fact rows (`release_facts`): a resolution or a row
    /// query then would answer from nothing. Raises on a frozen link too: a resolution interns
    /// names, and the rules read a link whose strings do not grow (D253).
    pub(crate) fn rows(&self) -> PyResult<()> {
        if self.inner.freeze_id().is_some() {
            return Err(PyValueError::new_err(
                "the link is frozen for the rules; resolutions and row queries ended with the pack phase",
            ));
        }
        if self.inner.core.facts.released {
            return Err(PyValueError::new_err(
                "the link released its fact rows when the pack phase ended",
            ));
        }
        Ok(())
    }

    /// Raises when the rows of `kind` were dropped: no pack declared it (`release_kinds`).
    pub(crate) fn rows_of(&self, kind: &str) -> PyResult<()> {
        self.rows()?;
        if self.inner.core.facts.dropped.contains(&kind) {
            return Err(PyValueError::new_err(format!(
                "the link dropped its {kind} rows: no pack declares the kind"
            )));
        }
        Ok(())
    }

    /// Applies one producer's batch through the sink's bookkeeping (`RefinedFields`): all of
    /// it, or none and the first conflict.
    fn apply(&mut self, producer: &str, batch: Refinements) -> Option<ConflictRow> {
        let producer = self.sid(producer);
        let conflicts = self.refined.apply(&mut self.inner.edges, producer, batch);
        let first = conflicts.first()?;
        let it = &self.inner.core.it;
        let field = match first.field {
            Field::Shape => "shape".to_string(),
            Field::ShapeDetail => "shape_detail".to_string(),
            Field::Attr(key) => format!("attr:{}", it.s(key)),
        };
        let owner = first.owner.map(|owner| it.s(owner).to_string());
        Some((
            conflicts.len(),
            field,
            first.id,
            owner,
            it.s(first.value).to_string(),
        ))
    }

    pub(crate) fn scope_index(&self, scope: u32) -> PyResult<usize> {
        let index = scope as usize;
        if index >= self.inner.scopes.len() {
            return Err(PyValueError::new_err(format!("no scope {scope}")));
        }
        Ok(index)
    }

    /// The index of scope `scope`, once `at` is checked to name one of its defs or its module
    /// (-1). A def index the scope's file does not have is an error the caller can handle, never
    /// a panic that ends the run.
    pub(crate) fn site_scope(&self, scope: u32, at: i32) -> PyResult<usize> {
        let index = self.scope_index(scope)?;
        let defs = self.inner.scopes[index].qualnames.len();
        if at < -1 || usize::try_from(at).is_ok_and(|at| at >= defs) {
            return Err(PyValueError::new_err(format!(
                "no def {at} in scope {scope}, which has {defs} defs"
            )));
        }
        Ok(index)
    }
}

#[pymethods]
impl Link {
    /// Seconds per stage of the last build: [(name, seconds)].
    fn timings(&self) -> Vec<(&'static str, f64)> {
        self.inner.timings.stages.clone()
    }

    /// Estimated heap bytes per part of the link: [(part, bytes)].
    fn heap(&self) -> Vec<(&'static str, usize)> {
        self.inner.heap()
    }

    /// Drops the rows of the query kinds not in `kept`, the kinds the packs declare: right after
    /// the link, only packs read them. False when the rows could not be dropped.
    fn release_kinds(&mut self, kept: Vec<String>) -> PyResult<bool> {
        self.inner
            .release_kinds(&kept)
            .map_err(PyValueError::new_err)
    }

    /// Ends the writes: the last pack output is applied, and the rules read the link from now
    /// on. An edge, a refinement or a symbol fact written after it is an error (D253).
    fn freeze(&mut self) {
        self.inner.freeze();
    }

    fn emit_changes<'py>(
        &mut self,
        py: Python<'py>,
        base: Base,
        load: Bound<'_, PyAny>,
    ) -> PyResult<Vec<(u32, Bound<'py, PyBytes>)>> {
        if self.inner.freeze_id().is_none() {
            return Err(PyValueError::new_err("rule changes need a frozen link"));
        }
        let mut journal = Journal::default();
        journal
            .produce(
                &self.inner,
                &base,
                &crate::page_loader(Some(&load)),
                self.threads,
            )
            .map_err(PyValueError::new_err)?;
        let pages = crate::numbered_bytes(py, &journal.pages);
        journal.pages.clear();
        self.contributions = Some((base, journal));
        Ok(pages)
    }

    #[getter]
    fn frozen(&self) -> bool {
        self.inner.freeze_id().is_some()
    }

    /// Drops the records' fact rows once the pack phase ends (D23): rules read edges, symbols
    /// and scopes, never rows. Resolutions and row queries raise after it. False when the rows
    /// could not be dropped because another holder shares them.
    fn release_facts(&mut self) -> PyResult<bool> {
        if self.sparse() {
            self.inner
                .core
                .facts
                .fetched()
                .map_err(PyValueError::new_err)?;
            self.inner.finish_consumers();
        }
        let released = self.inner.release_facts().map_err(PyValueError::new_err)?;
        self.import_names = None;
        self.calls.clear();
        if let Some(source) = self.discovery_source.take()
            && let Some(reader) = source.reader
        {
            reader.close();
        }
        Ok(released)
    }

    /// Writes what each analyzed file's edges read from other files and every repo file's
    /// interface to `path` (`Link::write_traces`), when the link was built with `trace`.
    fn write_traces(&self, path: &str) -> PyResult<()> {
        self.inner
            .write_traces(Path::new(path))
            .map_err(PyValueError::new_err)
    }

    fn sparse_db_opens(&self) -> usize {
        self.discovery_source
            .as_ref()
            .and_then(|source| source.reader.as_ref())
            .map_or(0, |reader| reader.opens())
    }

    fn discovery_batch(&self) -> usize {
        self.discovery_batch
    }
    fn sparse_consumers(&self) -> bool {
        self.sparse()
    }
    fn consumer_reads(&self) -> (usize, usize, usize, usize, usize) {
        if self.sparse() {
            let (reads, bytes) = self.inner.core.facts.consumer_reads();
            return (0, 0, 0, reads.saturating_sub(self.before_pack), bytes);
        }
        let (files, bytes) = self.inner.core.facts.demands();
        // Whole attachment reads uncompressed fact bodies. Report the same byte
        // count before and after decoding so a fallback stays visible.
        (
            self.attached.0,
            self.attached.1,
            self.attached.1,
            files,
            bytes,
        )
    }

    fn late_seed(&self) -> Vec<String> {
        self.inner.late_seed.clone()
    }

    fn seed_late(&mut self, paths: std::collections::BTreeSet<String>) -> PyResult<usize> {
        let request = &self
            .pending
            .as_ref()
            .ok_or_else(|| PyValueError::new_err("no selected link"))?
            .0;
        let facts = &self.inner.core.facts;
        let Some((ids, it)) = facts.late_batch(&paths) else {
            return Ok(0);
        };
        let batch = selected(request, &ids.iter().copied().collect());
        let pool = self.pool()?;
        let (_, mut data, stats) = pool
            .install(|| load_into(&batch, Some(it)))
            .map_err(PyValueError::new_err)?;
        if !stats.drifted.is_empty()
            || data.files.len() != ids.len()
            || stats.keys.len() != ids.len()
        {
            return Err(PyValueError::new_err("unstable late facts"));
        }
        data.release_reader();
        for ((&i, file), key) in ids.iter().zip(data.files).zip(stats.keys) {
            facts.seed_late(i, file).map_err(PyValueError::new_err)?;
            self.keys[i] = key;
        }
        Ok(ids.len())
    }

    fn fetched(&self) -> Vec<String> {
        self.inner.fetched.clone()
    }

    fn selected_ops(&self) -> usize {
        self.inner.selected_ops
    }
    fn trace_sorts(&self) -> usize {
        self.inner.core.rec.trace_sorts
    }

    fn link_counts(&self) -> (usize, usize, usize) {
        (
            self.inner.fact_files,
            self.inner.fact_reads,
            self.inner.producer_names,
        )
    }

    fn names_resolved(&self) -> usize {
        self.inner.core.names_resolved
    }

    /// Test-only comparison before either graph is consumed by a pack.
    fn graph_differences(&self, other: &Self) -> Vec<String> {
        let mut differences = Vec::new();
        macro_rules! compare {
            ($($table:ident),*) => { $(if self.$table()!=other.$table(){ differences.push(stringify!($table).to_string()); })* };
        }
        compare!(
            paths,
            scopes,
            module_index,
            symbols,
            reference_definitions,
            registry_calls,
            limit_sites,
            poison_origins,
            item_wrappers,
            hand_outs,
            outside_bases
        );
        let (a, b) = (&self.inner, &other.inner);
        if a.used != b.used {
            differences.push("used".to_string());
        }
        if !a.same_rows(b) {
            differences.push("edges".to_string());
        }
        for ((key, left), (_, right)) in a.state_tables().into_iter().zip(b.state_tables()) {
            if left != right {
                differences.push(key.to_string());
            }
        }
        // A write may only become visible in a future generation.
        // Compare the effects themselves as well as today's graph.
        let effect = |link: &CoreLink, owner: usize| {
            let scope = &link.scopes[owner];
            let path = &link.core.facts.files[scope.file as usize].path;
            link.work[owner].as_ref().map(|work| {
                hoglint_facts::link::answer::output_digest(&link.core.it, path, scope.module, work)
            })
        };
        if a.work.len() != b.work.len() || (0..a.work.len()).any(|i| effect(a, i) != effect(b, i)) {
            differences.push("producer_effects".into());
        }
        differences
    }

    /// Core edges followed by pack edges.
    fn edge_count(&self) -> usize {
        self.inner.edges.len()
    }

    /// Each module an edge sits in, once, in no order: a pack can site an edge in a module the
    /// graph does not hold, such as a third-party one.
    fn edge_modules(&self) -> Vec<String> {
        let link = &self.inner;
        let mut seen: FxHashSet<Sid> = FxHashSet::default();
        for id in 0..link.edges.len() as u32 {
            seen.insert(link.site_of(id).0);
        }
        seen.into_iter()
            .map(|module| link.core.it.s(module).to_string())
            .collect()
    }

    /// The distinct (source group, destination group, kind, context bits) of every edge whose
    /// two ends lie in different known groups, what `group_triples` lists, in one walk with no
    /// edge object. `sources` holds the group of each module an edge sits in (`edge_modules`),
    /// `groups` that of each graph module; None where it is not known. A target's module is the
    /// longest graph module that is its dotted name or prefixes it.
    fn group_edges(
        &self,
        groups: HashMap<String, Option<String>>,
        sources: HashMap<String, Option<String>>,
    ) -> PyResult<Vec<(String, String, String, u8)>> {
        let link = &self.inner;
        let it = &link.core.it;
        let edges = &link.edges;
        let module_group = |name: &str| -> Option<Option<&str>> {
            let mut head = name;
            loop {
                if let Some(group) = groups.get(head) {
                    return Some(group.as_deref());
                }
                head = &head[..head.rfind('.')?];
            }
        };
        let mut source_groups: FxHashMap<Sid, Option<&str>> = FxHashMap::default();
        let mut targets: FxHashMap<(Sid, Sid), Option<&str>> = FxHashMap::default();
        let mut found: FxHashSet<(&str, &str, Sid, u8)> = FxHashSet::default();
        for id in 0..edges.len() as u32 {
            let (module, _) = link.site_of(id);
            let source = if let Some(&group) = source_groups.get(&module) {
                group
            } else {
                let Some(group) = sources.get(it.s(module)) else {
                    return Err(PyKeyError::new_err(it.s(module).to_string()));
                };
                source_groups.insert(module, group.as_deref());
                group.as_deref()
            };
            let Some(source) = source else { continue };
            let (kind, ctx) = (edges.kind_of(id), edges.ctx_of(id));
            for target in edges.targets_of(id) {
                let destination = *targets.entry((target.m, target.s)).or_insert_with(|| {
                    let (module, symbol) = (it.s(target.m), it.s(target.s));
                    let name = if symbol.is_empty() {
                        module.to_string()
                    } else {
                        format!("{module}.{symbol}")
                    };
                    module_group(&name).flatten()
                });
                if let Some(destination) = destination.filter(|&group| group != source) {
                    found.insert((source, destination, kind, ctx));
                }
            }
        }
        let rows = found.into_iter().map(|(source, destination, kind, ctx)| {
            (
                source.to_string(),
                destination.to_string(),
                it.s(kind).to_string(),
                ctx,
            )
        });
        Ok(rows.collect())
    }

    /// Paths of every record, in fact order; a path's index is its file id.
    fn paths(&self) -> Vec<String> {
        self.inner
            .core
            .facts
            .files
            .iter()
            .map(|f| f.path.to_string())
            .collect()
    }

    /// Only positions may cross process boundaries. Native records and
    /// status are bound by the caller against this snapshot.
    fn scope_plan(&self) -> ScopePlan {
        let plan = self.inner.layout();
        (
            self.inner.layout_hit(),
            plan.winners.clone(),
            plan.names.clone(),
            plan.duplicates.clone(),
            plan.tests.clone(),
        )
    }

    /// The file id of each analyzed file's scope, in scope order.
    fn scope_files(&self) -> Vec<u32> {
        self.inner.scopes.iter().map(|s| s.file).collect()
    }

    /// Analyzed files in scope order: (file id, module, `is_package`, path context bits).
    fn scopes(&self) -> Vec<(u32, String, bool, u8)> {
        let it = &self.inner.core.it;
        self.inner
            .scopes
            .iter()
            .map(|s| (s.file, it.s(s.module).to_string(), s.is_package, s.base_ctx))
            .collect()
    }

    /// The module index (`hoglint_facts::link::paths::ModuleIndex`) in one call:
    /// - (module, path, `is_package`, from site-packages) per module with a file, in index order;
    /// - (path, module) per file with a module name, in fact order;
    /// - (module, stub path) per module whose `.pyi` sits next to its `.py`, in index order;
    /// - the first-party heads: the configured ones and the head of every repo file.
    fn module_index(&self) -> ModuleListing {
        let core = &self.inner.core;
        let (it, index, files) = (&core.it, &core.index, &core.facts.files);
        let path = |file: u32| files[file as usize].path.to_string();
        let modules = index
            .modules
            .iter()
            .map(|&module| {
                let file = index.path_of[&module];
                let site = index.site[file as usize];
                (
                    it.s(module).to_string(),
                    path(file),
                    index.package[&module],
                    site,
                )
            })
            .collect();
        let named = index
            .module_of_file
            .iter()
            .enumerate()
            .filter_map(|(file, found)| {
                found.map(|(module, _)| (path(file as u32), it.s(module).to_string()))
            })
            .collect();
        let stubs = index
            .modules
            .iter()
            .filter_map(|module| {
                let file = *index.stub_of.get(module)?;
                Some((it.s(*module).to_string(), path(file)))
            })
            .collect();
        let mut heads: Vec<String> = index
            .repo_heads
            .iter()
            .map(|&head| it.s(head).to_string())
            .collect();
        heads.sort_unstable();
        (modules, named, stubs, heads)
    }

    /// Whether a module or a namespace package of this name exists (`ModuleIndex::exists`).
    fn module_exists(&self, module: &str) -> bool {
        let core = &self.inner.core;
        core.it.get(module).is_some_and(|m| core.index.exists(m))
    }

    /// Whether a module is a package: a file module's `__init__`, else a namespace package
    /// (`ModuleIndex::is_package`).
    fn module_is_package(&self, module: &str) -> bool {
        let core = &self.inner.core;
        core.it
            .get(module)
            .is_some_and(|m| core.index.is_package(m))
    }

    /// The qualified name and the flags of every def of the analyzed file with this scope
    /// index, by def index: what `FileScope.qualnames`, `in_function` and `is_function_scope`
    /// read from the defs. Flags: bit 0, the def sits inside a function body; bit 1, it is a
    /// class.
    fn def_scopes<'py>(
        &self,
        py: Python<'py>,
        scope: u32,
    ) -> PyResult<(Vec<String>, Bound<'py, PyBytes>)> {
        self.rows()?;
        let found = &self.inner.scopes[self.scope_index(scope)?];
        let defs = &self.inner.core.facts.files[found.file as usize].defs;
        let it = &self.inner.core.it;
        let names = found
            .qualnames
            .iter()
            .map(|&s| it.s(s).to_string())
            .collect();
        let flags: Vec<u8> = found
            .in_function
            .iter()
            .zip(defs)
            .map(|(&inside, def)| u8::from(inside) | (u8::from(def.is_class()) << 1))
            .collect();
        Ok((names, PyBytes::new(py, &flags)))
    }

    fn file_id(&self, path: &str) -> Option<u32> {
        self.file_of.get(path).copied()
    }

    /// The JSON text of one top-level key of a record, as the extractor wrote it. `path` is the
    /// snapshot's path of the file: a cached record holds an empty one.
    fn raw<'py>(
        &self,
        py: Python<'py>,
        file: usize,
        key: &str,
    ) -> PyResult<Option<Bound<'py, PyBytes>>> {
        if file >= self.inner.core.facts.files.len() {
            return Err(PyKeyError::new_err(file));
        }
        Ok(self.raw_value(file, key)?.map(|raw| PyBytes::new(py, &raw)))
    }

    /// Each record's status in fact order, None for a record with no status: what `raw`
    /// gives for "status", for every record in one call.
    fn statuses(&self) -> Vec<Option<String>> {
        if let Some((exceptions, _)) = &self.headers {
            return self
                .inner
                .core
                .facts
                .files
                .iter()
                .map(|f| {
                    exceptions
                        .get(f.path.as_ref())
                        .cloned()
                        .unwrap_or_else(|| Some("ok".into()))
                })
                .collect();
        }
        self.inner
            .core
            .facts
            .files
            .iter()
            .map(|record| {
                record
                    .keys
                    .iter()
                    .any(|(name, _)| &**name == "status")
                    .then(|| record.status.to_string())
            })
            .collect()
    }

    /// Whether a record has rows under `key`, read off its key ranges with no JSON text.
    fn has_rows(&self, file: usize, key: &str) -> PyResult<bool> {
        if file >= self.inner.core.facts.files.len() {
            return Err(PyKeyError::new_err(file));
        }
        Ok(self.inner.core.facts.has_rows(file, key))
    }

    /// A module's table, or None when the module does not exist: (`is_package`, names in
    /// binding order as (name, binding), star import sources, lazy map in order). A binding is
    /// the `Binding` tuple of hoglint/core/symbols.py: ("class"|"def", def index, ""|"stub"), ("variable",),
    /// ("module", dotted), ("from", source, name) or ("alias", chain).
    #[expect(
        clippy::type_complexity,
        reason = "the row shape the Python side reads"
    )]
    fn table<'py>(
        &mut self,
        py: Python<'py>,
        module: &str,
    ) -> PyResult<
        Option<(
            bool,
            Vec<(String, Bound<'py, PyTuple>)>,
            Vec<String>,
            Vec<Pair>,
        )>,
    > {
        self.rows()?;
        let Some(module) = self.inner.core.it.get(module) else {
            return Ok(None);
        };
        let Some(id) = self.inner.core.table(module) else {
            return Ok(None);
        };
        let core = &self.inner.core;
        let it = &core.it;
        let table = core.table_at(id);
        let mut names = Vec::new();
        for (name, binding) in table.names.iter() {
            let marker = |stub: bool| if stub { "stub" } else { "" };
            let tuple = match binding {
                Binding::Class(idx, stub) => ("class", idx, marker(stub)).into_pyobject(py)?,
                Binding::Def(idx, stub) => ("def", idx, marker(stub)).into_pyobject(py)?,
                Binding::Variable => PyTuple::new(py, ["variable"])?,
                Binding::Module(dotted) => ("module", it.s(dotted)).into_pyobject(py)?,
                Binding::From(source, attr) => {
                    ("from", it.s(source), it.s(attr)).into_pyobject(py)?
                }
                Binding::Alias(chain) => ("alias", it.s(chain)).into_pyobject(py)?,
            };
            names.push((it.s(name).to_string(), tuple));
        }
        let stars = table
            .star_imports
            .iter()
            .map(|&s| it.s(s).to_string())
            .collect();
        let lazy = table
            .lazy
            .iter()
            .map(|(k, v)| (it.s(k).to_string(), it.s(v).to_string()))
            .collect();
        Ok(Some((table.is_package, names, stars, lazy)))
    }

    /// Top-level keys of a record.
    fn keys(&self, file: usize) -> Vec<String> {
        self.inner.core.facts.files[file]
            .keys
            .iter()
            .map(|(k, _)| k.to_string())
            .collect()
    }

    /// `graph.symbols` of the core: [(symbol, kind, path)] in insertion order.
    fn symbols(&self) -> Vec<(String, &'static str, String)> {
        let kinds = ["def", "async", "class"];
        let core = &self.inner.core;
        self.inner
            .symbols
            .order
            .iter()
            .map(|&(name, kind, file)| {
                (
                    core.it.s(name).to_string(),
                    kinds[kind as usize],
                    core.facts.files[file as usize].path.to_string(),
                )
            })
            .collect()
    }

    /// `graph.symbols` of the core as columns, in insertion order: (names, kind code of each
    /// (0 def, 1 async, 2 class) as bytes, file id of each as u32 bytes). No dict per symbol
    /// crosses.
    fn symbol_columns<'py>(
        &self,
        py: Python<'py>,
    ) -> (
        Vec<Bound<'py, PyString>>,
        Bound<'py, PyBytes>,
        Bound<'py, PyBytes>,
    ) {
        let order = &self.inner.symbols.order;
        let it = &self.inner.core.it;
        let names = order
            .iter()
            .map(|&(name, _, _)| PyString::new(py, it.s(name)))
            .collect();
        let kinds: Vec<u8> = order.iter().map(|&(_, kind, _)| kind).collect();
        let files: Vec<u32> = order.iter().map(|&(_, _, file)| file).collect();
        (names, PyBytes::new(py, &kinds), ids_bytes(py, &files))
    }

    /// Each `[discovery] reference_names` entry with the definition it resolves to, or None when
    /// it names nothing (the link's `reference_definitions`), in config order.
    fn reference_definitions(&self) -> Vec<(String, Option<String>)> {
        self.inner.reference_definitions.clone()
    }

    /// Each call of a registry's loader that names no registry of it, or names it by a value the
    /// link cannot read (the link's `registry_calls`): (path, line, loader, name, whether the name
    /// is a literal), sorted.
    fn registry_calls(&self) -> Vec<(String, u32, String, String, bool)> {
        (self.inner.registry_calls.iter())
            .map(|call| {
                let (path, loader, name) =
                    (call.path.clone(), call.loader.clone(), call.name.clone());
                (path, call.line, loader, name, call.literal)
            })
            .collect()
    }

    /// Each site where a written limit of the reading applies (the link's `limit_sites`):
    /// (path, line, limit, enclosing def, operation, what), sorted, once each.
    fn limit_sites(&self) -> Vec<(String, u32, String, String, String, String)> {
        (self.inner.limit_sites.iter())
            .map(|site| {
                let (path, limit) = (site.path.clone(), site.limit.clone());
                let (scope, operation) = (site.scope.clone(), site.operation.clone());
                (path, site.line, limit, scope, operation, site.what.clone())
            })
            .collect()
    }

    /// (path, line) of each line whose change may reach every name of every module, sorted, once
    /// each (the link's `poison_origins`).
    fn poison_origins(&self) -> Vec<(String, u32)> {
        self.inner.poison_origins.clone()
    }

    /// (the file of a decorated item, the file of a first-party wrapper limit 12 trusts on it),
    /// sorted, once each (the link's `item_wrappers`).
    fn item_wrappers(&self) -> Vec<(String, String)> {
        self.inner.item_wrappers.clone()
    }

    /// What each export module hands out by import (`Graph.hand_outs`): (module, handed names,
    /// kept names, whether its `__all__` cannot be read, listed names it binds by nothing the
    /// engine can tell, private names it lists and defines, the assignments of no literal constant
    /// its handed-out names resolve to), in module name order.
    #[expect(
        clippy::type_complexity,
        reason = "the row shape the Python side reads"
    )]
    fn hand_outs(
        &self,
    ) -> Vec<(
        &str,
        Vec<&str>,
        Vec<&str>,
        bool,
        Vec<&str>,
        Vec<&str>,
        Vec<&str>,
    )> {
        let it = &self.inner.core.it;
        let mut out: Vec<(
            &str,
            Vec<&str>,
            Vec<&str>,
            bool,
            Vec<&str>,
            Vec<&str>,
            Vec<&str>,
        )> = self
            .inner
            .hand_outs
            .iter()
            .map(|(&module, found)| {
                (
                    it.s(module),
                    sorted_names(it, &found.handed),
                    sorted_names(it, &found.kept),
                    found.unread,
                    sorted_names(it, &found.unknown),
                    sorted_names(it, &found.listed_private),
                    sorted_names(it, &found.unknown_values),
                )
            })
            .collect();
        out.sort();
        out
    }

    /// Applies one producer's refinements to edges (D22): for each edge id, the shape and shape
    /// detail to set (None keeps the edge's) and attrs to add after the edge's own. Applies none of
    /// them when a field conflicts (`RefinedFields`), and returns the first conflict.
    fn refine(
        &mut self,
        producer: &str,
        ids: &[u8],
        shapes: Vec<Option<String>>,
        details: Vec<Option<String>>,
        attrs: Vec<Vec<(String, String)>>,
    ) -> PyResult<Option<ConflictRow>> {
        self.writable("a refinement")?;
        let ids = ids_from(ids)?;
        if shapes.len() != ids.len() || details.len() != ids.len() || attrs.len() != ids.len() {
            return Err(PyValueError::new_err(
                "one shape, detail and attr list per edge",
            ));
        }
        let mut batch = Refinements::default();
        for (((id, shape), detail), pairs) in ids.into_iter().zip(shapes).zip(details).zip(attrs) {
            if id as usize >= self.inner.edges.len() {
                return Err(PyKeyError::new_err(id));
            }
            let shape = shape.map(|s| self.sid(&s));
            let detail = detail.map(|s| self.sid(&s));
            let pairs: Vec<(Sid, Sid)> = pairs
                .iter()
                .map(|(k, v)| (self.sid(k), self.sid(v)))
                .collect();
            batch.add(id, shape, detail, pairs);
        }
        Ok(self.apply(producer, batch))
    }

    #[pyo3(signature=(files, models, base=None, previous=None))]
    fn use_sites(
        &mut self,
        files: Vec<u32>,
        models: Vec<Pair>,
        base: Option<Base>,
        previous: Option<&[u8]>,
    ) -> PyResult<UseSites> {
        self.rows()?;
        let (tree, parent, dirty, _) = base.unwrap_or_default();
        let current: std::collections::BTreeSet<_> = models.into_iter().collect();
        let targets = current
            .iter()
            .map(|(m, s)| self.ent(m, s))
            .collect::<Vec<_>>();
        let rows = self.inner.model_sites(&targets);
        let mut stale = dirty
            .iter()
            .filter_map(|p| self.file_of.get(p).copied())
            .collect::<std::collections::HashSet<_>>();
        let mut saved = std::collections::BTreeMap::new();
        if !parent.is_empty()
            && let Some(data) = previous
            && let Ok((old, targets, values)) = serde_json::from_slice::<SiteImage>(data)
            && old == parent
        {
            // The producer delta covers changed references. A newly
            // promoted or demoted model also changes clean callers.
            let delta = current
                .symmetric_difference(&targets)
                .map(|(m, s)| self.ent(m, s))
                .collect::<Vec<_>>();
            stale.extend(self.inner.model_sites(&delta).into_keys());
            saved = values;
        }
        let mut reused = 0;
        let mut hits = std::collections::BTreeMap::new();
        let mut digests = Vec::new();
        for file in files {
            let Some(ids) = rows.get(&file) else { continue };
            let path = self.inner.core.facts.files[file as usize].path.as_ref();
            // A preceding pack can contribute attrs independently of
            // the writer. Never save or reuse the digest in that case.
            let plain = !ids
                .iter()
                .any(|id| self.inner.edges.refined.contains_key(id));
            let digest = if plain
                && !stale.contains(&file)
                && let Some(d) = saved.remove(path)
            {
                reused += 1;
                d
            } else {
                self.inner.site_digest(ids)
            };
            if plain && !tree.is_empty() {
                hits.insert(path.to_owned(), digest.clone());
            }
            digests.push((file, digest));
        }
        let cached = if tree.is_empty() {
            Vec::new()
        } else {
            serde_json::to_vec(&(tree, current, hits)).map_err(crate::invalid)?
        };
        Ok(UseSites {
            cached,
            reused,
            rows,
            digests,
        })
    }

    /// Group successful judgments by file, stripping the current handles.
    fn use_values(&self, staged: &Staged) -> PyResult<FxHashMap<u32, String>> {
        let r = &staged.refinements;
        let it = &self.inner.core.it;
        let mut out: FxHashMap<u32, Vec<_>> = FxHashMap::default();
        for (i, &id) in r.ids.iter().enumerate() {
            let row = (
                it.s(r.shapes[i].unwrap()),
                it.s(r.details[i].unwrap()),
                r.attrs[i]
                    .iter()
                    .map(|&(k, v)| (it.s(k), it.s(v)))
                    .collect::<Vec<_>>(),
            );
            out.entry(self.inner.file_key(id)).or_default().push(row);
        }
        out.into_iter()
            .map(|(k, v)| {
                serde_json::to_string(&v)
                    .map(|s| (k, s))
                    .map_err(crate::invalid)
            })
            .collect()
    }

    /// Rebind in discovery order before applying one atomic refinement batch.
    fn stage_uses(&mut self, sites: &UseSites, values: Vec<(u32, String)>) -> PyResult<Staged> {
        self.writable("a refinement")?;
        let mut refinements = Refinements::default();
        for (file, value) in values {
            let rows = sites
                .rows
                .get(&file)
                .ok_or_else(|| PyKeyError::new_err(file))?;
            let saved: Vec<ShapeRow> = serde_json::from_str(&value).map_err(crate::invalid)?;
            if saved.len() != rows.len() {
                return Err(PyValueError::new_err("different model site count"));
            }
            for (&id, (shape, detail, pairs)) in rows.iter().zip(saved) {
                if id as usize >= self.inner.edges.len() {
                    return Err(PyKeyError::new_err(id));
                }
                let attrs = pairs
                    .iter()
                    .map(|(k, v)| (self.sid(k), self.sid(v)))
                    .collect();
                refinements.add(id, Some(self.sid(&shape)), Some(self.sid(&detail)), attrs);
            }
        }
        Ok(Staged {
            refinements,
            failed: Vec::new(),
        })
    }

    /// Judges the `django.uses@1` refinements of the analyzed files `files` (file ids, in the
    /// producer's order) onto `models` in the link (`hoglint/packs/django/native_uses.py`), with no
    /// Python object per use, reading the shape code's names from `vocabulary` (the tables of
    /// hoglint/packs/django/shapes.py by name). Nothing is applied: `refine_staged` applies them;
    /// `Staged.failed` words the files it could not read.
    fn django_uses(
        &mut self,
        files: Vec<u32>,
        models: Vec<Pair>,
        mut vocabulary: HashMap<String, Vec<String>>,
    ) -> PyResult<Staged> {
        self.rows()?;
        let mut names = |name: &str| {
            vocabulary
                .remove(name)
                .ok_or_else(|| PyValueError::new_err(format!("the vocabulary has no {name}")))
        };
        let vocabulary = Vocabulary {
            managers: names("managers")?,
            scalar_terminals: names("scalar_terminals")?,
            single_terminals: names("single_terminals")?,
            meta_managers: names("meta_managers")?,
            meta_class_attrs: names("meta_class_attrs")?,
            write_methods: names("write_methods")?,
            instance_writes: names("instance_writes")?,
            subquery_calls: names("subquery_calls")?,
            value_methods: names("value_methods")?,
            sender_keywords: names("sender_keywords")?,
            annotation_terminals: names("annotation_terminals")?,
            local_assign_steps: names("local_assign_steps")?,
            union_steps: names("union_steps")?,
            alias_pass_steps: names("alias_pass_steps")?,
            alias_assign_steps: names("alias_assign_steps")?,
        };
        let models: Vec<Ent> = models.iter().map(|(m, s)| self.ent(m, s)).collect();
        let uses = self.inner.django_uses(&files, &models, &vocabulary);
        Ok(Staged {
            refinements: uses.refinements,
            failed: uses.failed,
        })
    }

    /// Refinements a link producer judged, as (edge ids, shapes, details, attrs): for the tests
    /// that read them.
    #[expect(
        clippy::type_complexity,
        reason = "the row shape the Python side reads"
    )]
    fn staged_columns<'py>(
        &self,
        py: Python<'py>,
        staged: &Staged,
    ) -> (
        Bound<'py, PyBytes>,
        Vec<Option<&str>>,
        Vec<Option<&str>>,
        Vec<Vec<(&str, &str)>>,
    ) {
        let it = &self.inner.core.it;
        let made = &staged.refinements;
        let text = |sid: &Option<Sid>| sid.map(|sid| it.s(sid));
        (
            ids_bytes(py, &made.ids),
            made.shapes.iter().map(text).collect(),
            made.details.iter().map(text).collect(),
            made.attrs
                .iter()
                .map(|pairs| pairs.iter().map(|&(k, v)| (it.s(k), it.s(v))).collect())
                .collect(),
        )
    }

    /// Applies the refinements a link producer judged, as `refine` does. `staged` is empty
    /// afterwards.
    fn refine_staged(
        &mut self,
        producer: &str,
        staged: &mut Staged,
    ) -> PyResult<Option<ConflictRow>> {
        self.writable("a staged refinement")?;
        let batch = std::mem::take(&mut staged.refinements);
        Ok(self.apply(producer, batch))
    }

    /// Records the facts packs wrote for some symbols: each symbol's (key, value) pairs replace
    /// whatever was written for it before, as `NativeSymbols.update` does.
    fn add_symbol_facts(&mut self, facts: Vec<(String, Vec<(String, String)>)>) -> PyResult<()> {
        self.writable("a symbol fact")?;
        for (name, pairs) in facts {
            let name = self.sid(&name);
            let pairs = pairs
                .iter()
                .map(|(key, value)| (self.sid(key), self.sid(value)))
                .collect();
            self.inner.symbols.added.insert(name, pairs);
        }
        Ok(())
    }

    /// Edge kinds in the order their first edge appears: core kinds, then pack kinds.
    fn kind_order(&self) -> Vec<String> {
        let it = &self.inner.core.it;
        self.inner
            .kind_order()
            .into_iter()
            .map(|kind| it.s(kind).to_string())
            .collect()
    }

    /// The inherit (`owner_attr` "class") or decorate ("decorated") facts of every edge, core
    /// and pack, for `SymbolFacts`: [(owner symbol, surface, names, frozen, called, resolved,
    /// classes)] in
    /// graph order.
    fn class_facts(&mut self, kind: &str, owner_attr: &str) -> Vec<ClassFact> {
        match self.inner.kind_sid(kind) {
            Some(kind) => {
                // The pack phase builds the index by kind it reads; the freeze built it already.
                self.inner.pack_ids_of_kind(kind);
                self.inner.class_facts(kind, owner_attr)
            }
            None => Vec::new(),
        }
    }

    /// The bases of each third-party class an inherit edge reaches, read from its sources
    /// (`Link::outside_bases`), sorted by class: the evaluator's ancestry goes on through them,
    /// so `SymbolFacts` must too.
    fn outside_bases(&self) -> Vec<(String, Vec<String>)> {
        let mut out: Vec<(String, Vec<String>)> = self
            .inner
            .outside_bases
            .iter()
            .map(|(class, bases)| (class.clone(), bases.clone()))
            .collect();
        out.sort_unstable();
        out
    }

    fn install_inputs(
        &mut self,
        py: Python<'_>,
        headers: Option<&[u8]>,
    ) -> PyResult<(usize, usize)> {
        self.writable("installing consumer inputs")?;
        let pool = self.pool()?;
        py.detach(|| {
            pool.install(|| {
                let (request, trace) = self.pending.take().ok_or("already attached")?;
                let stats = if let Some(data) = headers
                    && !trace
                    && request.db.is_some()
                {
                    self.attach_metadata(&request, data)?;
                    self.discovery_source = Some(request);
                    (self.inner.fact_reads, 0)
                } else {
                    let strings = self.inner.consumer_interner();
                    let (it, files, whole) = load_into(&request, Some(strings))?;
                    self.attached = (files.files.len(), whole.body_bytes);
                    if !whole.drifted.is_empty()
                        || self
                            .keys
                            .iter()
                            .enumerate()
                            .any(|(i, k)| k.is_some() && whole.keys.get(i) != Some(k))
                    {
                        return Err("changed consumer inputs".to_string());
                    }
                    self.keys = whole.keys;
                    self.inner.attach_inputs(it, files, trace)?;
                    (whole.hits, whole.extracted)
                };
                Ok(stats)
            })
        })
        .map_err(PyValueError::new_err)
    }
    /// The number of core edges: pack edges come after them.
    fn core_count(&self) -> usize {
        self.inner.edges.core_len()
    }

    /// Every edge's provenance address in words, with the hex digest of its unrefined row, by
    /// id (D254): a core edge is ("core", pass, path, ordinal), a pack edge (pack, step, item,
    /// ordinal).
    fn addressed_edges(&self) -> Vec<((String, String, String, u32), String)> {
        self.inner
            .addressed_edges()
            .into_iter()
            .map(|(text, digest)| (text, hex(&digest)))
            .collect()
    }

    /// (edges, edges whose address an earlier edge has, a digest of every address with its
    /// row's digest, in address order).
    fn address_summary(&self) -> (usize, usize, String) {
        self.inner.address_summary()
    }

    /// Adds pack edges after every edge the link holds (D22), one list per field with a value
    /// per edge: kinds, producers, paths, modules, scopes, lines, columns, surfaces, targets
    /// ((module, symbol) pairs), resolutions, context bits, via pairs, uses, shapes, shape
    /// details, attrs. `pack` names the pack of the step that made them and `items` the
    /// (item, edges) runs of its items, in order (D254); with no runs they belong to no item.
    /// Returns the first new edge id.
    #[expect(
        clippy::too_many_arguments,
        reason = "one column per edge field, as Python passes them"
    )]
    fn add_edges(
        &mut self,
        kinds: Vec<String>,
        producers: Vec<String>,
        sites: Vec<(String, String, String, u32, u32)>,
        surfaces: Vec<String>,
        targets: Vec<Vec<Pair>>,
        resolutions: Vec<String>,
        contexts: Vec<u8>,
        via: Vec<Vec<Pair>>,
        uses: Vec<String>,
        shapes: Vec<(String, String)>,
        attrs: Vec<Vec<(String, String)>>,
        pack: &str,
        items: Vec<(String, u32)>,
    ) -> PyResult<usize> {
        self.writable("an edge")?;
        let count = kinds.len();
        let lengths = [
            producers.len(),
            sites.len(),
            surfaces.len(),
            targets.len(),
            resolutions.len(),
            contexts.len(),
            via.len(),
            uses.len(),
            shapes.len(),
            attrs.len(),
        ];
        if lengths.iter().any(|&length| length != count) {
            return Err(PyValueError::new_err("one value per edge in every field"));
        }
        if !items.is_empty() && items.iter().map(|&(_, n)| n as usize).sum::<usize>() != count {
            return Err(PyValueError::new_err(
                "the item runs do not cover the edges",
            ));
        }
        let first = self.inner.edges.len();
        let mut rows = Vec::with_capacity(count);
        for at in 0..count {
            let (path, module, scope, line, col) = &sites[at];
            let res = Res::of_name(&resolutions[at]).ok_or_else(|| {
                PyValueError::new_err(format!("no resolution {}", resolutions[at]))
            })?;
            let ents = |link: &mut Link, pairs: &[Pair]| -> Vec<Ent> {
                pairs.iter().map(|(m, s)| link.ent(m, s)).collect()
            };
            let row = NewPackRow {
                kind: self.sid(&kinds[at]),
                producer: self.sid(&producers[at]),
                path: self.sid(path),
                file: self.file_of.get(path.as_str()).copied().unwrap_or(NO_FILE),
                module: self.sid(module),
                scope: self.sid(scope),
                line: *line,
                col: *col,
                surface: self.sid(&surfaces[at]),
                targets: ents(self, &targets[at]),
                res,
                ctx: contexts[at],
                via: ents(self, &via[at]),
                use_: self.sid(&uses[at]),
                shape: self.sid(&shapes[at].0),
                shape_detail: self.sid(&shapes[at].1),
                attrs: attrs[at]
                    .iter()
                    .map(|(k, v)| (self.sid(k), self.sid(v)))
                    .collect(),
            };
            rows.push(row);
        }
        let pack = self.sid(pack);
        let items: Vec<(Sid, u32)> = items.iter().map(|(item, n)| (self.sid(item), *n)).collect();
        self.inner
            .add_pack(rows, pack, &items)
            .map_err(PyValueError::new_err)?;
        Ok(first)
    }

    /// Edges as tuples: (kind, path, module, scope, line, column, surface, targets ((module,
    /// symbol), ...), resolution, context bits, via ((module, symbol), ...), use, attrs ((key,
    /// value), ...), shape, shape detail, producer), with what refinements set.
    fn edges<'py>(&self, py: Python<'py>, ids: &[u8]) -> PyResult<Bound<'py, PyList>> {
        let ids = ids_from(ids)?;
        let link = &self.inner;
        let edges = &link.edges;
        let it = &link.core.it;
        let mut strings: FxHashMap<Sid, Bound<'py, PyString>> = FxHashMap::default();
        let mut text = |sid: Sid| -> Bound<'py, PyString> {
            strings
                .entry(sid)
                .or_insert_with(|| PyString::new(py, it.s(sid)))
                .clone()
        };
        let mut paths: FxHashMap<u32, Bound<'py, PyString>> = FxHashMap::default();
        let mut out = Vec::with_capacity(ids.len());
        for id in ids {
            if id as usize >= edges.len() {
                return Err(PyKeyError::new_err(id));
            }
            let pairs = |ents: &[Ent], text: &mut dyn FnMut(Sid) -> Bound<'py, PyString>| {
                let items: Vec<Bound<'py, PyTuple>> = ents
                    .iter()
                    .map(|e| PyTuple::new(py, [text(e.m), text(e.s)]))
                    .collect::<PyResult<_>>()?;
                PyTuple::new(py, items)
            };
            let targets = pairs(edges.targets_of(id), &mut text)?;
            let via = pairs(edges.via_of_id(id), &mut text)?;
            let attrs: Vec<Bound<'py, PyTuple>> = edges
                .attrs_with(id)
                .map(|&(k, v)| PyTuple::new(py, [text(k), text(v)]))
                .collect::<PyResult<_>>()?;
            let (shape, shape_detail) = edges.shape_of(id);
            let path = paths
                .entry(link.file_key(id))
                .or_insert_with(|| PyString::new(py, link.path_of_edge(id)))
                .clone();
            let (module, scope) = link.site_of(id);
            let (line, col) = link.line_col(id);
            let fields: [Bound<'py, PyAny>; 16] = [
                text(edges.kind_of(id)).into_any(),
                path.into_any(),
                text(module).into_any(),
                text(scope).into_any(),
                line.into_pyobject(py)?.into_any(),
                col.into_pyobject(py)?.into_any(),
                text(edges.surface_of(id)).into_any(),
                targets.into_any(),
                PyString::new(py, edges.res_of(id).name()).into_any(),
                edges.ctx_of(id).into_pyobject(py)?.into_any(),
                via.into_any(),
                text(edges.use_of(id)).into_any(),
                PyTuple::new(py, attrs)?.into_any(),
                text(shape).into_any(),
                text(shape_detail).into_any(),
                text(edges.producer_of(id)).into_any(),
            ];
            out.push(PyTuple::new(py, fields)?);
        }
        PyList::new(py, out)
    }
}

/// Links facts from a JSONL file (one record per line) under a link config (JSON text).
/// `threads` caps the worker threads; 0 uses every core.
#[pyfunction]
#[pyo3(signature = (path, config, threads=0))]
pub(crate) fn link_jsonl(
    py: Python<'_>,
    path: &str,
    config: &str,
    threads: usize,
) -> PyResult<Link> {
    let config: LinkConfig = LinkConfig::from_json(config)
        .map_err(|e| PyValueError::new_err(format!("link config: {e}")))?;
    let path = path.to_string();
    let pool = rayon::ThreadPoolBuilder::new()
        .num_threads(threads)
        .build()
        .map_err(|e| PyValueError::new_err(format!("threads: {e}")))?;
    let inner = py
        .detach(move || {
            pool.install(|| -> Result<CoreLink, String> {
                let text = std::fs::read(&path).map_err(|e| format!("read {path}: {e}"))?;
                let mut it = Interner::new();
                let facts = decode_lines(&mut it, text).map_err(|e| e.to_string())?;
                CoreLink::build(&config, it, facts)
            })
        })
        .map_err(PyValueError::new_err)?;
    let file_of: FxHashMap<String, u32> = inner
        .core
        .facts
        .files
        .iter()
        .enumerate()
        .map(|(i, f)| (f.path.to_string(), i as u32))
        .collect();
    let keys = vec![None; file_of.len()];
    Ok(Link {
        inner,
        file_of,
        keys,
        drifted: Vec::new(),
        import_names: None,
        calls: FxHashMap::default(),
        patterns: Vec::new(),
        matched: Vec::new(),
        threads,
        contributions: None,
        pending: None,
        headers: None,
        limits: None,
        view_delta: None,
        before_pack: 0,
        discovery_source: None,
        discovery_batch: 0,
        attached: (0, 0),
        queries: crate::answers::discovery::Directory::default(),
        refined: RefinedFields::default(),
        installed: None,
        focus_symbols: None,
    })
}

/// The dotted module name of each path under the source roots (`ModuleNamer::module_of`), in
/// path order, for Python with no link at hand: the first-party heads of a config that names
/// none, and the module renames of a compare.
#[pyfunction]
pub(crate) fn module_names(source_roots: Vec<String>, paths: Vec<String>) -> Vec<String> {
    let namer = ModuleNamer::new(&source_roots, FxHashMap::default());
    paths.iter().map(|path| namer.module_of(path).0).collect()
}

fn strings(spec: &serde_json::Value, key: &str) -> Vec<String> {
    spec[key]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|v| v.as_str().map(str::to_string))
        .collect()
}

/// The extractor's full and lite configs from its options as JSON (`link_blobs`).
fn extract_configs(extract: &str) -> PyResult<(ExtractConfig, ExtractConfig)> {
    let spec: serde_json::Value = serde_json::from_str(extract)
        .map_err(|e| PyValueError::new_err(format!("extract options: {e}")))?;
    let watch = Watch {
        callees: strings(&spec, "watch_callees"),
        prefixes: strings(&spec, "watch_prefixes"),
        keys: strings(&spec, "watch_keys"),
        hooks: strings(&spec, "watch_hooks"),
        aliased: strings(&spec, "watch_aliased"),
        mentions: strings(&spec, "watch_mentions"),
    };
    configs(
        strings(&spec, "first_party"),
        &strings(&spec, "kinds"),
        watch,
        &strings(&spec, "lite_kinds"),
    )
    .map_err(PyValueError::new_err)
}

/// A file's path and the digest of each name other files can read of it.
type FileInterface = (
    String,
    Vec<(String, String)>,
    Vec<String>,
    std::collections::BTreeSet<String>,
);

/// The interface of each blob (`trace::interface`): what other files can read of it, a digest
/// per name, from its facts alone. Blobs are (path, blob oid, read from the working tree), facts
/// come from the fact database `db` or are extracted, as `link_blobs` reads them. For the
/// predictor, which compares a changed file's interface with its base's.
#[pyfunction]
#[pyo3(signature = (repo, blobs, extract, db=None))]
pub(crate) fn blob_interfaces(
    py: Python<'_>,
    repo: &str,
    blobs: Vec<(String, String, bool)>,
    extract: &str,
    db: Option<String>,
) -> PyResult<Vec<FileInterface>> {
    let (full, lite) = extract_configs(extract)?;
    let request = BlobRequest {
        repo: repo.into(),
        blobs: blobs
            .into_iter()
            .map(|(path, oid, from_disk)| Blob {
                path,
                oid,
                from_disk,
            })
            .collect(),
        external: Vec::new(),
        full,
        lite,
        db: db.map(Into::into),
        reader: None,
        recover: true,
    };
    py.detach(move || -> Result<Vec<FileInterface>, String> {
        let (it, facts, _) = load(&request)?;
        facts
            .files
            .iter()
            .enumerate()
            .map(|(file, record)| {
                let digests = detailed_interface(&it, &facts, file)?
                    .into_iter()
                    .map(|(name, digest)| (name, format!("{digest:016x}")))
                    .collect();
                Ok((
                    record.path.to_string(),
                    digests,
                    hoglint_facts::link::trace::scan_names(&it, record),
                    record
                        .imports
                        .iter()
                        .filter_map(|row| {
                            row.target
                                .filter(|_| row.level == 0)
                                .map(|id| it.s(id).to_owned())
                        })
                        .collect(),
                ))
            })
            .collect()
    })
    .map_err(PyValueError::new_err)
}

/// Keep discovery order while loading only the selected source bodies.
fn selected(request: &BlobRequest, wanted: &FxHashSet<usize>) -> BlobRequest {
    let offset = request.blobs.len();
    BlobRequest {
        repo: request.repo.clone(),
        blobs: request
            .blobs
            .iter()
            .enumerate()
            .filter(|(i, _)| wanted.contains(i))
            .map(|(_, b)| b.clone())
            .collect(),
        external: request
            .external
            .iter()
            .enumerate()
            .filter(|(i, _)| wanted.contains(&(offset + i)))
            .map(|(_, b)| b.clone())
            .collect(),
        full: request.full.clone(),
        lite: request.lite.clone(),
        db: request.db.clone(),
        reader: request.reader.clone(),
        recover: request.recover,
    }
}

/// A missing lookup requests its backing record, including failed
/// lookups. Defer whole-pack inputs until producers finish.
fn selected_link(
    config: &LinkConfig,
    request: &BlobRequest,
    stored: &HashMap<String, Vec<u8>>,
    hints: &FxHashSet<u32>,
    used: &hoglint_facts::link::used::Index,
    late: Option<&[u8]>,
    selection: Option<&hoglint_facts::link::Selection>,
) -> Result<(CoreLink, BlobStats), String> {
    let paths = request
        .blobs
        .iter()
        .map(|b| b.path.as_str())
        .chain(request.external.iter().map(|(p, _)| p.as_str()))
        .collect::<Vec<_>>();
    let analyzed: FxHashSet<_> = config.analyzed.iter().map(String::as_str).collect();
    let wanted: FxHashSet<_> = paths
        .iter()
        .enumerate()
        .filter(|(_, path)| {
            hints.contains(&hoglint_facts::link::demand::fingerprint(path))
                || analyzed.contains(**path)
                    && selection.map_or_else(
                        || !stored.contains_key(**path),
                        |s| s.dirty.contains(**path),
                    )
        })
        .map(|(i, _)| i)
        .collect();
    let subset = selected(request, &wanted);
    let (it, facts, local) = load_into(&subset, None)?;
    let mut ids: Vec<_> = wanted.into_iter().collect();
    ids.sort_unstable();
    if !local.drifted.is_empty() || ids.len() != local.keys.len() {
        return Err("unstable producer inputs".into());
    }
    let keys = std::sync::Arc::new(std::sync::Mutex::new(
        ids.into_iter().zip(local.keys).collect::<HashMap<_, _>>(),
    ));
    let facts = facts.sparse(&paths)?;
    let asked = keys.clone();
    let source = request.clone();
    let fetch = std::sync::Arc::new(move |i: usize, it: Interner| {
        let mut one = BlobRequest {
            repo: source.repo.clone(),
            blobs: Vec::new(),
            external: Vec::new(),
            full: source.full.clone(),
            lite: source.lite.clone(),
            db: source.db.clone(),
            reader: source.reader.clone(),
            recover: source.recover,
        };
        let path = if let Some(blob) = source.blobs.get(i) {
            one.blobs.push(blob.clone());
            &blob.path
        } else {
            let record = &source.external[i - source.blobs.len()];
            one.external.push(record.clone());
            &record.0
        };
        let (_, mut data, mut local) = load_into(&one, Some(it))?;
        if !local.drifted.is_empty()
            || local.keys.len() != 1
            || data.files.len() != 1
            || data.files[0].path.as_ref() != path
        {
            return Err("unstable foreign input".into());
        }
        asked
            .lock()
            .expect("input keys")
            .insert(i, local.keys.remove(0));
        data.release_reader();
        Ok(data)
    });
    let mut link = CoreLink::build_with(
        config,
        it,
        facts,
        stored,
        used,
        Some(fetch),
        late,
        selection,
    )?;
    link.fact_reads = keys.lock().expect("input keys").len();
    link.fact_files = link.fact_reads;
    let mut stats = BlobStats::default();
    stats.keys.resize(paths.len(), None);
    for (&i, k) in keys.lock().expect("input keys").iter() {
        stats.keys[i].clone_from(k);
    }
    Ok((link, stats))
}

/// Links a snapshot given as blobs: (path, blob oid, read from the working tree) in discovery
/// order, then third-party files as (record path, file). Facts come from the fact database `db`
/// (a SQLite file, one per facts id) or are extracted in process. `extract` is the extractor's options as JSON: `first_party`,
/// kinds, `watch_callees`, `watch_prefixes`, `watch_keys`, `watch_hooks`, `lite_kinds`. `recover`
/// is the shell's fact source: true extracts an entry the database cannot give again from git or
/// disk, false serves recorded facts only and fails a miss with its path. Returns the link and
/// (cache hits, files extracted).
#[pyfunction]
#[pyo3(signature = (repo, blobs, external, extract, config, db=None, threads=0, recover=true, stored=None, used=None, seeds=None, prefetch=None,late=None,dirty=None,questions=None,layout=None))]
#[expect(
    clippy::too_many_arguments,
    reason = "the keyword arguments of the Python entry point"
)]
#[expect(
    clippy::too_many_lines,
    reason = "the Python adapter transfers owned inputs into the selected pool"
)]
pub(crate) fn link_blobs(
    py: Python<'_>,
    repo: &str,
    blobs: Vec<(String, String, bool)>,
    external: Vec<(String, String)>,
    extract: &str,
    config: &str,
    db: Option<String>,
    threads: usize,
    recover: bool,
    stored: Option<HashMap<String, Vec<u8>>>,
    used: Option<Vec<u8>>,
    seeds: Option<HashMap<String, Vec<u8>>>,
    prefetch: Option<Vec<String>>,
    late: Option<Vec<u8>>,
    dirty: Option<std::collections::BTreeSet<String>>,
    questions: Option<hoglint_facts::link::answer::Questions>,
    layout: Option<Vec<u8>>,
) -> PyResult<(Link, (usize, usize))> {
    let config: LinkConfig = LinkConfig::from_json(config)
        .map_err(|e| PyValueError::new_err(format!("link config: {e}")))?;
    let pool =
        crate::shared_pool(threads).map_err(|e| PyValueError::new_err(format!("threads: {e}")))?;
    let (full, lite) = extract_configs(extract)?;
    let request = BlobRequest {
        repo: repo.into(),
        blobs: blobs
            .into_iter()
            .map(|(path, oid, from_disk)| Blob {
                path,
                oid,
                from_disk,
            })
            .collect(),
        external: external
            .into_iter()
            .map(|(path, file)| (path, file.into()))
            .collect(),
        full,
        lite,
        db: db.map(Into::into),
        reader: stored.as_ref().map(|_| std::sync::Arc::default()),
        recover,
    };
    let pending = stored.as_ref().map(|_| (request.clone(), config.trace));
    let (inner, stats, keys, drifted) = py
        .detach(move || {
            pool.install(|| -> Result<Loaded, String> {
                let (link, stats) = if let Some(mut stored) = stored {
                    let layout = if let Some(bytes) = layout {
                        let mut packed = HashMap::from([("layout".to_string(), bytes)]);
                        crate::answers::unpack(&mut packed)?;
                        Some(std::sync::Arc::new(
                            serde_json::from_slice(&packed["layout"]).map_err(|e| e.to_string())?,
                        ))
                    } else {
                        None
                    };
                    let selection = dirty.map(|dirty| hoglint_facts::link::Selection {
                        layout,
                        dirty,
                        questions: questions.unwrap_or_default(),
                    });
                    if selection.is_none() {
                        crate::answers::unpack(&mut stored)?;
                    }
                    let mut seeds = seeds.unwrap_or_default();
                    crate::answers::unpack(&mut seeds)?;
                    let mut hints = FxHashSet::default();
                    hints.extend(
                        prefetch
                            .unwrap_or_default()
                            .iter()
                            .map(|path| hoglint_facts::link::demand::fingerprint(path)),
                    );
                    for data in seeds.values() {
                        hints.extend(hoglint_facts::link::answer::seed(data)?);
                    }
                    let index = serde_json::from_slice(used.as_deref().unwrap_or(b"{}"))
                        .map_err(|e| e.to_string())?;
                    let (link, stats) = selected_link(
                        &config,
                        &request,
                        &stored,
                        &hints,
                        &index,
                        late.as_deref(),
                        selection.as_ref(),
                    )?;
                    (link, stats)
                } else {
                    let started = std::time::Instant::now();
                    let (it, facts, stats) = load(&request)?;
                    let read = started.elapsed().as_secs_f64();
                    let mut link = CoreLink::build(&config, it, facts)?;
                    link.timings.stages.insert(0, ("facts", read));
                    for (at, stage) in stats.stages.iter().enumerate() {
                        link.timings.stages.insert(at + 1, *stage);
                    }
                    (link, stats)
                };
                Ok((
                    link,
                    (stats.hits, stats.extracted),
                    stats.keys,
                    stats.drifted,
                ))
            })
        })
        .map_err(|e: String| PyValueError::new_err(e))?;
    let file_of = inner
        .core
        .facts
        .files
        .iter()
        .enumerate()
        .map(|(i, f)| (f.path.to_string(), i as u32))
        .collect();
    Ok((
        Link {
            inner,
            file_of,
            keys,
            drifted,
            import_names: None,
            calls: FxHashMap::default(),
            patterns: Vec::new(),
            matched: Vec::new(),
            threads,
            contributions: None,
            pending,
            headers: None,
            limits: None,
            view_delta: None,
            before_pack: 0,
            discovery_source: None,
            discovery_batch: 0,
            attached: (0, 0),
            queries: crate::answers::discovery::Directory::default(),
            refined: RefinedFields::default(),
            installed: None,
            focus_symbols: None,
        },
        stats,
    ))
}
