//! The full link emits a directory of content hashes. Python requests
//! individual payloads only for publication of a changed directory page.

mod candidates;
pub(crate) mod discovery;
use crate::invalid;
use crate::link::{Link, module_names};
use hoglint_facts::link::answer;
use hoglint_facts::link::trace::Kind;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use rayon::prelude::*;
use rustc_hash::{FxHashMap, FxHashSet};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet, HashMap};

// Twelve bits keep a root small and bound the amplification of rewriting
// a single page. Each entry is a SHA-256 key followed by a SHA-256 value.
const PAGES: usize = 4096;
type Hash = [u8; 32];
type ListingDelta = (BTreeMap<String, Vec<u8>>, Vec<String>);

fn bucket(hash: &Hash) -> usize {
    u16::from_be_bytes([hash[0], hash[1]]) as usize >> 4
}

#[pyclass(frozen)]
pub(crate) struct Sections {
    #[pyo3(get)]
    posting_counts: (usize, usize),
    pages: Vec<Vec<u8>>,
    bodies: HashMap<Hash, Vec<u8>>,
    by_key: HashMap<Hash, Hash>,
    directory: Vec<u8>,
    #[pyo3(get)]
    truth: BTreeMap<String, String>,
}

#[pymethods]
impl Sections {
    #[getter]
    fn directory<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.directory)
    }

    fn page<'py>(&self, py: Python<'py>, i: usize) -> PyResult<Bound<'py, PyBytes>> {
        let data = self
            .pages
            .get(i)
            .ok_or_else(|| PyValueError::new_err("invalid directory page"))?;
        Ok(PyBytes::new(py, data))
    }

    fn body<'py>(&self, py: Python<'py>, digest: &[u8]) -> PyResult<Bound<'py, PyBytes>> {
        let data = self
            .bodies
            .get(digest)
            .ok_or_else(|| PyValueError::new_err("unknown section"))?;
        Ok(PyBytes::new(py, data))
    }

    fn get<'py>(&self, py: Python<'py>, key: &str) -> Option<Bound<'py, PyBytes>> {
        let hash: Hash = Sha256::digest(key).into();
        self.by_key
            .get(&hash)
            .map(|id| PyBytes::new(py, &self.bodies[id]))
    }

    #[staticmethod]
    fn prior_questions(mut seeds: HashMap<String, Vec<u8>>) -> PyResult<answer::Questions> {
        unpack(&mut seeds).map_err(invalid)?;
        let mut it = Interner::new();
        let mut queries = answer::Questions::new();
        queries.insert(("flags".to_owned(), String::new()));
        for (file, bytes) in &seeds {
            let parsed = answer::parse(bytes).map_err(invalid)?;
            let local = parsed.strings.iter().map(|s| it.intern(s)).collect();
            let d = answer::decode(&it, &parsed, local).map_err(invalid)?;
            if d.path != *file {
                return Err(invalid("wrong seed owner"));
            }
            answer::questions(&it, d.module, &d.work, &mut queries);
        }
        Ok(queries)
    }

    #[staticmethod]
    fn input_names(inputs: HashMap<String, Vec<u8>>) -> PyResult<answer::Questions> {
        answer::input_names(&inputs).map_err(invalid)
    }

    #[staticmethod]
    fn contributes(
        inputs: HashMap<String, Vec<u8>>,
        questions: answer::Questions,
        dirty: BTreeSet<String>,
    ) -> PyResult<bool> {
        let mut it = Interner::new();
        Ok(!answer::select_inputs(&mut it, &inputs, &questions, &dirty)
            .map_err(invalid)?
            .is_empty())
    }

    #[new]
    fn new(values: BTreeMap<String, Vec<u8>>) -> Self {
        Self::collect(values.into_iter().collect(), BTreeMap::new())
    }
}

impl Sections {
    fn collect(values: Vec<(String, Vec<u8>)>, truth: BTreeMap<String, String>) -> Self {
        let hashed: Vec<(Hash, Hash, Vec<u8>)> = values
            .into_par_iter()
            .map(|(key, data)| {
                (
                    Sha256::digest(key).into(),
                    Sha256::digest(&data).into(),
                    data,
                )
            })
            .collect();
        let mut bodies = HashMap::with_capacity(hashed.len());
        let mut by_key = HashMap::with_capacity(hashed.len());
        let mut slots = vec![Vec::new(); PAGES];
        for (key, id, data) in hashed {
            slots[bucket(&key)].push((key, id));
            by_key.insert(key, id);
            bodies.entry(id).or_insert(data);
        }
        let pages: Vec<Vec<u8>> = slots
            .into_par_iter()
            .map(|mut entries| {
                entries.sort_unstable();
                let mut page = Vec::with_capacity(entries.len() * 64);
                for (key, id) in entries {
                    page.extend_from_slice(&key);
                    page.extend_from_slice(&id);
                }
                page
            })
            .collect();
        let mut directory = Vec::with_capacity(PAGES * 32);
        for page in &pages {
            directory.extend_from_slice(&Sha256::digest(page));
        }
        Self {
            posting_counts: (0, 0),
            pages,
            bodies,
            by_key,
            directory,
            truth,
        }
    }
}

// The store hashes the packed bytes. A bulk read can pass verified
// frames straight to the link and inflate them on its worker pool.
const FRAME: &[u8; 4] = b"HLZ4";
fn pack(section: &[u8]) -> Vec<u8> {
    let mut packed = FRAME.to_vec();
    packed.extend(lz4_flex::compress_prepend_size(section));
    packed
}

pub(crate) fn unpack(stored: &mut HashMap<String, Vec<u8>>) -> Result<(), String> {
    stored.par_iter_mut().try_for_each(|(_, bytes)| {
        *bytes = inflate(bytes)?;
        Ok(())
    })
}
fn inflate(bytes: &[u8]) -> Result<Vec<u8>, String> {
    let packed = bytes
        .strip_prefix(FRAME)
        .ok_or("section: unknown compression")?;
    let (size, body) =
        lz4_flex::block::uncompressed_size(packed).map_err(|e| format!("section: {e}"))?;
    if size > 128 * 1024 * 1024 {
        return Err("section: oversized answer".to_owned());
    }
    let data = lz4_flex::decompress(body, size).map_err(|e| format!("section: {e}"))?;
    if data.len() != size {
        return Err("section: length mismatch".to_owned());
    }
    Ok(data)
}

use answer::views::{self, Page};
// Finer pages keep a wide relist from copying most clean writers.
const VIEWS: usize = 1024;
fn view_bucket(file: &str) -> usize {
    u16::from_le_bytes(
        Sha256::digest(file.as_bytes())[..2]
            .try_into()
            .expect("two bytes"),
    ) as usize
        % VIEWS
}
fn view_key(i: usize) -> String {
    format!("views/{i}")
}
fn view_bytes(page: &Page) -> Vec<u8> {
    let mut bytes = Vec::new();
    for (name, data) in page {
        for field in [name.as_bytes(), data.as_slice()] {
            bytes.extend_from_slice(&(field.len() as u32).to_le_bytes());
            bytes.extend_from_slice(field);
        }
    }
    pack(&bytes)
}
fn field<'a>(data: &mut &'a [u8]) -> Result<&'a [u8], String> {
    let (size, rest) = data.split_at_checked(4).ok_or("short field")?;
    let n = u32::from_le_bytes(size.try_into().map_err(|_| "bad length")?);
    let (value, tail) = rest
        .split_at_checked(n as usize)
        .ok_or("short field body")?;
    *data = tail;
    Ok(value)
}
fn open_view(i: usize, data: &[u8]) -> Result<Page, String> {
    let packed = data.strip_prefix(FRAME).ok_or("bad view frame")?;
    let (size, body) = lz4_flex::block::uncompressed_size(packed).map_err(|e| e.to_string())?;
    if size > 128 * 1024 * 1024 {
        return Err("oversized view".into());
    }
    let bytes = lz4_flex::decompress(body, size).map_err(|e| e.to_string())?;
    let mut rest = bytes.as_slice();
    let mut page = Page::new();
    while !rest.is_empty() {
        let path = std::str::from_utf8(field(&mut rest)?).map_err(|e| e.to_string())?;
        if view_bucket(path) != i
            || page
                .insert(path.to_owned(), field(&mut rest)?.to_vec())
                .is_some()
        {
            return Err("wrong view owner".into());
        }
    }
    Ok(page)
}
fn replace_views(
    link: &hoglint_facts::link::Link,
    dirty: &BTreeSet<String>,
    pages: &mut [Page],
) -> Result<BTreeSet<usize>, String> {
    let mut changed = BTreeSet::new();
    let mut pending = dirty.clone();
    for (scope, slot) in link.scopes.iter().zip(&link.work) {
        let file = link.core.facts.files[scope.file as usize].path.as_ref();
        if pending.remove(file) {
            let at = view_bucket(file);
            let next = views::encode(&link.core.it, slot.as_ref().ok_or("missing writer")?, scope);
            if pages[at].get(file) != Some(&next) {
                pages[at].insert(file.to_owned(), next);
                changed.insert(at);
            }
        }
    }
    for file in pending {
        let at = view_bucket(&file);
        if pages[at].remove(&file).is_some() {
            changed.insert(at);
        }
    }
    Ok(changed)
}
#[pymethods]
impl Link {
    fn changed_views(&self) -> (usize, usize, usize, usize) {
        let sizes =
            |pages: &[(String, Vec<u8>)]| pages.iter().map(|(_, data)| data.len()).sum::<usize>();
        let views = self.view_delta.as_deref().unwrap_or_default();
        let queries = &self.queries.changes;
        (views.len(), sizes(views), queries.len(), sizes(queries))
    }
    fn view_counts(&self) -> (usize, usize, usize) {
        self.inner.view_counts()
    }
    /// Installs the writers' views, the dirty writers' from their new work. With `files`, only
    /// the modules of `files` and of the dirty writers get theirs (a focused check), and only
    /// the shards that hold them are read; the shards a dirty writer changes are still written
    /// whole (`view_delta`). Gives (shards read, their bytes).
    #[pyo3(signature = (reader, dirty, files=None))]
    fn install_views(
        &mut self,
        py: Python<'_>,
        reader: &Bound<'_, PyAny>,
        dirty: BTreeSet<String>,
        files: Option<BTreeSet<String>>,
    ) -> PyResult<(usize, usize)> {
        self.writable("installing writer views")?;
        let wanted = files.map(|files| self.wanted_writers(&files, &dirty));
        let mut shards = vec![wanted.is_none(); VIEWS];
        if let Some(wanted) = &wanted {
            let link = &self.inner;
            for (scope, &on) in link.scopes.iter().zip(wanted) {
                if on {
                    shards[view_bucket(&link.core.facts.files[scope.file as usize].path)] = true;
                }
            }
            for path in &dirty {
                shards[view_bucket(path)] = true;
            }
        }
        let (data, bytes) = read_shards(reader, &shards, view_key, "missing writer shard")?;
        let pool = self.pool()?;
        py.detach(|| {
            pool.install(|| {
                let mut pages = data
                    .par_iter()
                    .enumerate()
                    .map(|(i, d)| {
                        d.as_ref()
                            .map_or_else(|| Ok(Page::new()), |d| open_view(i, d))
                    })
                    .collect::<Result<Vec<_>, String>>()?;
                let changed = replace_views(&self.inner, &dirty, &mut pages)?;
                self.view_delta = Some(
                    changed
                        .par_iter()
                        .map(|&i| (view_key(i), view_bytes(&pages[i])))
                        .collect(),
                );
                self.inner
                    .install_views(&pages, view_bucket, wanted.as_deref())
            })
        })
        .map_err(invalid)?;
        let link = &self.inner;
        self.installed = wanted.map(|wanted| {
            link.scopes
                .iter()
                .zip(&wanted)
                .filter(|(_, on)| **on)
                .map(|(scope, _)| scope.module)
                .collect()
        });
        let prior = previous(reader, "limits")?.ok_or_else(|| invalid("missing limit owners"))?;
        self.limits = Some(
            self.inner
                .patch_limits(
                    decode_limits(&prior).map_err(invalid)?,
                    &dirty,
                    encode_limits,
                )
                .map_err(invalid)?,
        );
        Ok((shards.iter().filter(|on| **on).count(), bytes))
    }
}

impl Link {
    /// Per writer, whether `install_views` with `files` installs it: every writer of a module
    /// that one of `files` or of the dirty writers belongs to.
    fn wanted_writers(&self, files: &BTreeSet<String>, dirty: &BTreeSet<String>) -> Vec<bool> {
        let link = &self.inner;
        let mut modules = FxHashSet::default();
        for scope in &link.scopes {
            let path: &str = &link.core.facts.files[scope.file as usize].path;
            if files.contains(path) || dirty.contains(path) {
                modules.insert(scope.module);
            }
        }
        link.scopes
            .iter()
            .map(|scope| modules.contains(&scope.module))
            .collect()
    }
}

fn encode_limits(state: &answer::Limits) -> Result<Vec<u8>, String> {
    let bytes = bincode::serde::encode_to_vec(state, bincode::config::standard())
        .map_err(|e| e.to_string())?;
    Ok(lz4_flex::compress_prepend_size(&bytes))
}

fn decode_limits(previous: &[u8]) -> Result<answer::Limits, String> {
    let data = lz4_flex::decompress_size_prepended(previous).map_err(|e| e.to_string())?;
    let (state, n): (answer::Limits, usize) = bincode::serde::decode_from_slice(
        &data,
        bincode::config::standard().with_limit::<134_217_728>(),
    )
    .map_err(|e| e.to_string())?;
    if n != data.len() {
        return Err("invalid limit contributions".to_owned());
    }
    Ok(state)
}

struct Producer {
    view: Vec<u8>,
    path: String,
    effects: Vec<u8>,
    rows: Vec<u8>,
    writes: Vec<u8>,
    digest: Option<String>,
}
#[pymethods]
impl Link {
    /// The next prediction round needs only writes from the current
    /// frontier and, for listing edits, the new lookup answers.
    fn change_parts(
        &self,
        roots: Vec<String>,
        blobs: BTreeMap<String, String>,
        frontier: BTreeSet<String>,
    ) -> PyResult<Sections> {
        let link = &self.inner;
        let core = &link.core;
        let mut values = Vec::new();
        for (scope, slot) in link.scopes.iter().zip(&link.work) {
            let path = core.facts.files[scope.file as usize].path.as_ref();
            if frontier.contains(path) {
                let work = slot
                    .as_ref()
                    .ok_or_else(|| PyValueError::new_err("missing work"))?;
                let writes = answer::write_values(&core.it, work);
                values.push((
                    format!("writes/{path}"),
                    serde_json::to_vec(&writes).map_err(invalid)?,
                ));
            }
        }
        if !blobs.is_empty() {
            listing(link, roots, blobs, &mut values).map_err(PyValueError::new_err)?;
        }
        Ok(Sections::collect(values, BTreeMap::new()))
    }

    fn finish_selected(&mut self, data: &[u8]) -> PyResult<usize> {
        let prior = serde_json::from_slice(data).map_err(invalid)?;
        self.inner.finish_selected(prior).map_err(invalid)
    }
    fn questions(&self, dirty: BTreeSet<String>) -> answer::Questions {
        let l = &self.inner;
        let mut queries = answer::Questions::new();
        for (scope, slot) in l.scopes.iter().zip(&l.work) {
            let path = &l.core.facts.files[scope.file as usize].path;
            if dirty.contains(path.as_ref())
                && let Some(w) = slot
            {
                answer::questions(&l.core.it, scope.module, w, &mut queries);
            }
        }
        queries
    }

    #[pyo3(signature=(roots,blobs,oracle))]
    fn answer_parts(
        &self,
        py: Python<'_>,
        roots: Vec<String>,
        blobs: BTreeMap<String, String>,
        oracle: bool,
    ) -> PyResult<Sections> {
        let link = &self.inner;
        if link.work.len() != link.scopes.len() || link.work.iter().any(Option::is_none) {
            return Err(PyValueError::new_err("incomplete link journal"));
        }
        let pool = self.pool()?;
        py.detach(|| pool.install(|| parts(link, roots, blobs, oracle, self)))
            .map_err(PyValueError::new_err)
    }
}

/// Keep the linker's actual choices, including namespace packages and
/// external files. Reimplementing shadowing in the predictor would let
/// its view of a package drift from the one that answered the lookup.
fn lookups(
    link: &hoglint_facts::link::Link,
    counts: &BTreeMap<&str, usize>,
    values: &mut Vec<(String, Vec<u8>)>,
) -> Result<(), String> {
    let core = &link.core;
    let index = &core.index;
    let names: BTreeSet<_> = index
        .modules
        .iter()
        .chain(&index.dirs)
        .chain(&index.repo_heads)
        .chain(&link.first_party)
        .copied()
        .collect();
    let path = |file: &u32| core.facts.files[*file as usize].path.as_ref();
    for id in names {
        let module = core.it.s(id);
        let selected = index.path_of.get(&id);
        let binding = (
            index.exists(id),
            selected.map(path),
            index.stub_of.get(&id).map(path),
            index.is_package(id),
            selected.is_some_and(|&file| index.site[file as usize]),
        );
        let head = (
            index.repo_heads.contains(&id),
            link.first_party.contains(&id),
        );
        let count = counts.get(module).copied().unwrap_or_default();
        let data = serde_json::to_vec(&(count, binding, head)).map_err(|e| e.to_string())?;
        values.push((format!("lookup/{module}"), data));
    }
    Ok(())
}

/// The envelope pins framework sources, configured spellings and policy.
/// Reuse both ordered answers only with an unchanged source inventory.
fn participants(link: &hoglint_facts::link::Link) -> Result<(String, Vec<u8>), String> {
    let cold;
    let index = if let Some(index) = &link.participants {
        index
    } else {
        cold = link.participants(BTreeMap::new());
        &cold
    };
    Ok((
        "participants".into(),
        serde_json::to_vec(index).map_err(|e| e.to_string())?,
    ))
}

fn late(link: &hoglint_facts::link::Link) -> Result<(String, Vec<u8>), String> {
    let bases: BTreeMap<_, _> = link.outside_bases.iter().collect();
    let data =
        serde_json::to_vec(&(bases, &link.reference_definitions)).map_err(|e| e.to_string())?;
    Ok(("late".into(), data))
}

fn scope_plan(link: &hoglint_facts::link::Link) -> Result<(String, Vec<u8>), String> {
    Ok((
        "layout".into(),
        pack(&serde_json::to_vec(link.layout()).map_err(|e| e.to_string())?),
    ))
}
fn parts(
    link: &hoglint_facts::link::Link,
    roots: Vec<String>,
    blobs: BTreeMap<String, String>,
    oracle: bool,
    owner: &Link,
) -> Result<Sections, String> {
    let keys = &owner.keys;
    let it = &link.core.it;
    let path = |owner: usize| -> &str {
        link.core.facts.files[link.scopes[owner].file as usize]
            .path
            .as_ref()
    };
    let answers = link
        .work
        .par_iter()
        .enumerate()
        .map(|(owner, work)| {
            let work = work.as_ref().ok_or("missing answer")?;
            let file = path(owner);
            let module = link.scopes[owner].module;
            let writes =
                serde_json::to_vec(&answer::write_values(it, work)).map_err(|e| e.to_string())?;
            let (view, body) = views::encode_pair(it, work, &link.scopes[owner]);
            let rows = pack(&body);
            let effects = pack(&answer::probes(it, file, module, work));
            Ok(Producer {
                path: file.to_owned(),
                view,
                rows,
                effects,
                writes,
                digest: oracle.then(|| answer::output_digest(it, file, module, work)),
            })
        })
        .collect::<Result<Vec<_>, String>>()?;
    let mut counts = (0, 0);
    let mut values = postings(link, &mut counts)?;
    values.push(scope_plan(link)?);
    if owner.queries.changes.len() == VIEWS {
        values.extend_from_slice(&owner.queries.changes);
    } else {
        values.extend(discovery::Directory::cold(link));
    }
    values.push(("limits".into(), encode_limits(&link.all_limits()?)?));
    values.push(("headers".into(), crate::link::headers(link, keys)?));
    let mut inputs = answer::Inputs::new();
    inputs.entry("flags".into()).or_default();
    for (owner, work) in link.work.iter().enumerate() {
        answer::inputs(
            it,
            path(owner),
            work.as_ref().ok_or("missing work")?,
            &mut inputs,
        );
    }
    values.extend(
        inputs
            .into_par_iter()
            .map(|(key, mut rows)| (key, answer::pack_inputs(it, &mut rows)))
            .collect::<Vec<_>>(),
    );
    values.extend(link_values(link)?);
    let mut truth = BTreeMap::new();
    let mut pages = vec![Page::new(); VIEWS];
    for Producer {
        view,
        path,
        effects,
        rows,
        writes,
        digest,
    } in answers
    {
        pages[view_bucket(&path)].insert(path.clone(), view);
        values.push((format!("candidate/{path}"), rows));
        values.push((format!("answer/{path}"), effects));
        values.push((format!("writes/{path}"), writes));
        if let Some(hash) = digest {
            truth.insert(path, hash);
        }
    }
    values.extend(
        pages
            .par_iter()
            .enumerate()
            .map(|(i, page)| (view_key(i), view_bytes(page)))
            .collect::<Vec<_>>(),
    );
    listing(link, roots, blobs, &mut values)?;
    let mut result = Sections::collect(values, truth);
    result.posting_counts = counts;
    Ok(result)
}

fn listing(
    link: &hoglint_facts::link::Link,
    roots: Vec<String>,
    blobs: BTreeMap<String, String>,
    values: &mut Vec<(String, Vec<u8>)>,
) -> Result<(), String> {
    let start = values.len();
    let modules = module_names(roots, blobs.keys().cloned().collect());
    let mut owners: BTreeMap<String, Vec<String>> = BTreeMap::new();
    for ((path, oid), module) in blobs.into_iter().zip(modules) {
        values.push((format!("blob/{path}"), oid.into_bytes()));
        owners.entry(module).or_default().push(path);
    }
    let mut counts = BTreeMap::new();
    for (module, paths) in &owners {
        for end in module
            .match_indices('.')
            .map(|(i, _)| i)
            .chain([module.len()])
        {
            *counts.entry(&module[..end]).or_default() += paths.len();
        }
    }
    lookups(link, &counts, values)?;
    for (module, paths) in owners {
        values.push((
            format!("owners/{module}"),
            serde_json::to_vec(&paths).map_err(|e| e.to_string())?,
        ));
    }
    // Enumeration is needed only for a listing change, when deleting a
    // file can retire a namespace sentinel with no concrete owner.
    let mut keys = values[start..]
        .iter()
        .map(|(key, _)| key)
        .collect::<Vec<_>>();
    keys.sort_unstable();
    values.push((
        "inventory".into(),
        serde_json::to_vec(&keys).map_err(|e| e.to_string())?,
    ));
    Ok(())
}

type Row<'a> = (u32, &'a str, &'a str);

/// A name can be read under several independent predicates. Share a local
/// path dictionary, but preserve a distinct list for each (kind, name).
fn posting_data(rows: Vec<Row<'_>>) -> Result<Vec<u8>, String> {
    // Partitioning sorted, unique rows by shard preserves their order.
    debug_assert!(rows.windows(2).all(|pair| pair[0] < pair[1]));
    let mut paths = Vec::new();
    let mut ids = FxHashMap::default();
    let mut groups = Vec::new();
    for group in rows.chunk_by(|a, b| a.0 == b.0 && a.1 == b.1) {
        let mut readers = Vec::with_capacity(group.len());
        for &(_, _, file) in group {
            readers.push(*ids.entry(file).or_insert_with(|| {
                paths.push(file);
                paths.len() - 1
            }));
        }
        groups.push((group[0].0, group[0].1, readers));
    }
    serde_json::to_vec(&(paths, groups)).map_err(|e| e.to_string())
}

fn postings(
    link: &hoglint_facts::link::Link,
    counts: &mut (usize, usize),
) -> Result<Vec<(String, Vec<u8>)>, String> {
    let core = &link.core;
    let mut index = Index::default();
    for (owner, work) in link.work.iter().enumerate() {
        let work = work.as_ref().ok_or("missing answer")?;
        let file = core.facts.files[link.scopes[owner].file as usize]
            .path
            .as_ref();
        counts.0 += read_index(&core.it, file, &work.reads, &mut index);
        counts.1 += work.reads.len();
    }
    index
        .into_par_iter()
        .map(|(module, rows)| posting_sections(module, rows))
        .collect::<Result<Vec<_>, _>>()
        .map(|parts| parts.into_iter().flatten().collect())
}

const SHARDS: usize = 16;
const WIDE: usize = 2048;

fn posting_shard(file: &str) -> usize {
    use std::hash::{DefaultHasher, Hash, Hasher};
    let mut hash = DefaultHasher::new();
    file.hash(&mut hash);
    hash.finish() as usize % SHARDS
}

/// The posting of a wide reader: its rows sit in `SHARDS` shard sections.
fn wide_posting() -> Vec<u8> {
    format!(r#"{{"shards":{SHARDS}}}"#).into_bytes()
}

fn posting_count(module: &str, n: usize) -> (String, Vec<u8>) {
    (format!("read-count/{module}"), n.to_string().into_bytes())
}

/// A reader can add many keys at once. Keep its rows together so
/// changing one file does not renumber the other path dictionaries.
fn posting_sections(
    module: &str,
    mut rows: Vec<Row<'_>>,
) -> Result<Vec<(String, Vec<u8>)>, String> {
    let key = format!("read/{module}");
    rows.sort_unstable();
    rows.dedup();
    let total = rows.len();
    if total < WIDE {
        return Ok(vec![(key, posting_data(rows)?)]);
    }
    let mut groups = vec![Vec::new(); SHARDS];
    for row in rows {
        groups[posting_shard(row.2)].push(row);
    }
    let mut parts = vec![(key, wide_posting()), posting_count(module, total)];
    for (i, rows) in groups.into_iter().enumerate() {
        parts.push((format!("shard/{i}/{module}"), posting_data(rows)?));
    }
    Ok(parts)
}

use hoglint_facts::link::intern::Interner;

type Index<'a> = FxHashMap<&'a str, Vec<Row<'a>>>;
type Parts = Vec<(String, Vec<u8>)>;

fn read_index<'a>(
    it: &'a Interner,
    file: &'a str,
    reads: &[answer::TraceRow],
    index: &mut Index<'a>,
) -> usize {
    let mut lookups = 0;
    let domains = [Kind::Glob, Kind::Outside, Kind::Used, Kind::Flag];
    let mask = domains.iter().fold(0, |bits, kind| bits | 1 << *kind as u8);

    // Adjacent reads of the same module share a posting list. Each list
    // is sorted before encoding, independently of index traversal order.
    for group in reads.chunk_by(|a, b| a.0 == b.0) {
        let module = it.s(group[0].0);
        if group.iter().any(|row| row.2 & !mask != 0) {
            lookups += 1;
            let rows = index.entry(module).or_default();
            for &(_, n, kinds) in group {
                let mut bits = kinds & !mask;
                while bits != 0 {
                    rows.push((1u32 << bits.trailing_zeros(), it.s(n), file));
                    bits &= bits - 1;
                }
            }
        }
        for &(_, n, kinds) in group {
            let mut bits = kinds & mask;
            while bits != 0 {
                let bit = 1u32 << bits.trailing_zeros();
                bits &= bits - 1;
                let name = it.s(n);
                let key = if bit == 1 << Kind::Used as u8 && !name.is_empty() {
                    name
                } else {
                    module
                };
                index.entry("<domains>").or_default().push((bit, key, file));
            }
            // A touched package is also a touch of every descendant.
            let touched = 1 << Kind::TouchedModule as u8;
            if kinds & touched != 0 {
                for (i, _) in module.match_indices('.') {
                    index
                        .entry(&module[..i])
                        .or_default()
                        .push((touched, "", file));
                }
            }
        }
    }
    lookups
}

type Posting = (Vec<String>, Vec<(u32, String, Vec<usize>)>);

fn previous(reader: &Bound<'_, PyAny>, key: &str) -> PyResult<Option<Vec<u8>>> {
    reader.call_method1("get", (key,))?.extract()
}

/// The stored shards `shards` marks, None for the others, and their bytes in all. A marked
/// shard the reader lacks is an error, `missing`.
fn read_shards(
    reader: &Bound<'_, PyAny>,
    shards: &[bool],
    key: fn(usize) -> String,
    missing: &str,
) -> PyResult<(Vec<Option<Vec<u8>>>, usize)> {
    let data = shards
        .iter()
        .enumerate()
        .map(|(i, &wanted)| {
            if !wanted {
                return Ok(None);
            }
            previous(reader, &key(i))?
                .ok_or_else(|| invalid(missing))
                .map(Some)
        })
        .collect::<PyResult<Vec<_>>>()?;
    let bytes = data.iter().flatten().map(Vec::len).sum();
    Ok((data, bytes))
}

/// What a link records of itself beside its writers' answers: its participants, its late
/// answers and the inputs it used.
fn link_values(link: &hoglint_facts::link::Link) -> Result<Vec<(String, Vec<u8>)>, String> {
    Ok(vec![
        participants(link)?,
        late(link)?,
        (
            "used".into(),
            serde_json::to_vec(&link.used).map_err(|e| e.to_string())?,
        ),
    ])
}

fn retained_rows<'a>(prior: &'a Posting, dirty: &BTreeSet<String>) -> PyResult<Vec<Row<'a>>> {
    let (paths, groups) = prior;
    let mut merged = Vec::new();
    for (bit, name, ids) in groups {
        for &id in ids {
            let file = paths.get(id).ok_or_else(|| invalid("bad posting index"))?;
            if !dirty.contains(file) {
                merged.push((*bit, name.as_str(), file.as_str()));
            }
        }
    }
    Ok(merged)
}

// Keep the cold representation across threshold crossings. A writer's
// entire set belongs to one shard, so set cardinalities add exactly.
fn patch_wide(
    reader: &Bound<'_, PyAny>,
    module: &str,
    dirty: &BTreeSet<String>,
    before: &[Row<'_>],
    next: &[Row<'_>],
    values: &mut Parts,
) -> PyResult<bool> {
    let bytes = previous(reader, &format!("read-count/{module}"))?
        .ok_or_else(|| invalid("missing posting count"))?;
    let count: usize = serde_json::from_slice(&bytes).map_err(invalid)?;
    let total = count
        .checked_sub(before.len())
        .and_then(|n| n.checked_add(next.len()))
        .ok_or_else(|| invalid("bad posting count"))?;
    if total < WIDE {
        return Ok(false);
    }
    if count != total {
        values.push(posting_count(module, total));
    }
    let group = |rows: &[Row<'_>]| rows.iter().map(|r| posting_shard(r.2)).collect::<Vec<_>>();
    let old_ids = group(before);
    let new_ids = group(next);
    for i in 0..SHARDS {
        let old = before
            .iter()
            .zip(&old_ids)
            .filter_map(|(r, &s)| (s == i).then_some(*r));
        let new = next
            .iter()
            .zip(&new_ids)
            .filter_map(|(r, &s)| (s == i).then_some(*r));
        if old.eq(new.clone()) {
            continue;
        }
        let key = format!("shard/{i}/{module}");
        let bytes = previous(reader, &key)?.ok_or_else(|| invalid("missing posting shard"))?;
        let prior = serde_json::from_slice(&bytes).map_err(invalid)?;
        let mut merged = retained_rows(&prior, dirty)?;
        merged.extend(new);
        merged.sort_unstable();
        merged.dedup();
        values.push((key, posting_data(merged).map_err(invalid)?));
    }
    Ok(true)
}

/// Replace a producer's complete contribution. Membership is a set even
/// when several touched descendants imply the same ancestor read.
fn patch_postings(
    reader: &Bound<'_, PyAny>,
    dirty: &BTreeSet<String>,
    mut old: Index<'_>,
    mut new: Index<'_>,
    removed: &mut Vec<String>,
    values: &mut Parts,
) -> PyResult<()> {
    for module in old
        .keys()
        .chain(new.keys())
        .copied()
        .collect::<BTreeSet<_>>()
    {
        let mut before = old.remove(module).unwrap_or_default();
        let mut rows = new.remove(module).unwrap_or_default();
        before.sort_unstable();
        before.dedup();
        rows.sort_unstable();
        rows.dedup();
        if before == rows {
            continue;
        }
        let key = format!("read/{module}");
        let mut prior: Vec<Posting> = vec![];
        if let Some(data) = previous(reader, &key)? {
            if data == wide_posting() {
                if patch_wide(reader, module, dirty, &before, &rows, values)? {
                    continue;
                }
                removed.push(format!("read-count/{module}"));
                for i in 0..SHARDS {
                    let part = format!("shard/{i}/{module}");
                    let bytes =
                        previous(reader, &part)?.ok_or_else(|| invalid("missing posting shard"))?;
                    prior.push(serde_json::from_slice(&bytes).map_err(invalid)?);
                    removed.push(part);
                }
            } else {
                prior.push(serde_json::from_slice(&data).map_err(invalid)?);
            }
            removed.push(key);
        } else if !before.is_empty() {
            return Err(invalid("missing reverse posting"));
        }
        let mut merged = Vec::new();
        for shard in &prior {
            merged.extend(retained_rows(shard, dirty)?);
        }
        merged.extend(rows);
        if !merged.is_empty() {
            values.extend(posting_sections(module, merged).map_err(invalid)?);
        }
    }
    Ok(())
}

#[pymethods]
impl Link {
    fn delta_parts(
        &self,
        reader: &Bound<'_, PyAny>,
        dirty: BTreeSet<String>,
        blobs: BTreeMap<String, String>,
        listing_delta: Option<ListingDelta>,
    ) -> PyResult<(Sections, Vec<String>, usize)> {
        let link = &self.inner;
        let it = &link.core.it;
        let mut removed = vec![];
        let mut values = vec![];
        let mut packed = HashMap::new();
        for file in &dirty {
            let key = format!("answer/{file}");
            if let Some(data) = previous(reader, &key)? {
                packed.insert(file.clone(), data);
                removed.push(key);
                removed.push(format!("writes/{file}"));

                removed.push(format!("candidate/{file}"));
            }
            if let Some(id) = blobs.get(file) {
                values.push((format!("blob/{file}"), id.as_bytes().to_vec()));
            }
        }
        unpack(&mut packed).map_err(invalid)?;
        let mut prior = Interner::new();
        let mut traces = Vec::new();
        let mut expired = answer::Inputs::new();
        let mut added = answer::Inputs::new();
        for (file, bytes) in &packed {
            let parsed = answer::parse(bytes).map_err(invalid)?;
            let local = parsed.strings.iter().map(|s| prior.intern(s)).collect();
            let decoded = answer::decode(&prior, &parsed, local).map_err(invalid)?;
            if &decoded.path != file {
                return Err(invalid("wrong old producer"));
            }
            answer::inputs(&prior, file, &decoded.work, &mut expired);
            traces.push((file, decoded.work.reads));
        }
        let mut old = Index::default();
        for (file, reads) in &traces {
            read_index(&prior, file, reads, &mut old);
        }
        let mut new = Index::default();
        let mut encoded = 0;
        for (scope, slot) in link.scopes.iter().zip(&link.work) {
            let file = link.core.facts.files[scope.file as usize].path.as_ref();
            if !dirty.contains(file) {
                continue;
            }
            let work = slot.as_ref().ok_or_else(|| invalid("missing work"))?;
            encoded += 1;
            answer::inputs(it, file, work, &mut added);
            values.push((
                format!("candidate/{file}"),
                pack(&answer::residual(it, work)),
            ));
            values.push((
                format!("answer/{file}"),
                pack(&answer::probes(it, file, scope.module, work)),
            ));
            values.push((
                format!("writes/{file}"),
                serde_json::to_vec(&answer::write_values(it, work)).map_err(invalid)?,
            ));
            read_index(it, file, &work.reads, &mut new);
        }
        patch_postings(reader, &dirty, old, new, &mut removed, &mut values)?;
        patch_inputs(
            reader,
            &dirty,
            &mut prior,
            it,
            expired,
            added,
            &mut removed,
            &mut values,
        )?;
        self.consumer_delta(&mut values)?;
        values.extend(link_values(link).map_err(invalid)?);
        if let Some((mut updates, drops)) = listing_delta {
            values.push(scope_plan(link).map_err(invalid)?);
            removed.extend(drops);
            // The writer loop already supplied the new blobs.
            updates.retain(|key, _| !key.starts_with("blob/"));
            values.extend(updates);
        }
        let sections = Sections::collect(values, BTreeMap::new());
        Ok((sections, removed, encoded))
    }
}

// Remove by owner so one deletion can expose a shadowed contribution.
#[expect(
    clippy::too_many_arguments,
    reason = "the two snapshots use separate string tables and output lists"
)]
fn patch_inputs(
    reader: &Bound<'_, PyAny>,
    dirty: &BTreeSet<String>,
    prior: &mut Interner,
    it: &Interner,
    mut expired: answer::Inputs,
    mut added: answer::Inputs,
    removed: &mut Vec<String>,
    values: &mut Parts,
) -> PyResult<()> {
    for key in expired
        .keys()
        .chain(added.keys())
        .cloned()
        .collect::<BTreeSet<_>>()
    {
        let mut old = expired.remove(&key).unwrap_or_default();
        let mut new = added.remove(&key).unwrap_or_default();
        let update = answer::pack_inputs(it, &mut new);
        if answer::pack_inputs(prior, &mut old) == update {
            continue;
        }
        let mut rows = if let Some(bytes) = previous(reader, &key)? {
            removed.push(key.clone());
            answer::unpack_inputs(prior, &bytes).map_err(invalid)?
        } else if !old.is_empty() {
            return Err(invalid("missing writer contribution"));
        } else {
            vec![]
        };
        rows.retain(|(file, _, _)| !dirty.contains(file));
        rows.extend(answer::unpack_inputs(prior, &update).map_err(invalid)?);
        if !rows.is_empty() || key == "flags" {
            values.push((key, answer::pack_inputs(prior, &mut rows)));
        }
    }
    Ok(())
}

impl Link {
    fn consumer_delta(&self, values: &mut Vec<(String, Vec<u8>)>) -> PyResult<()> {
        values.extend_from_slice(
            self.view_delta
                .as_ref()
                .ok_or_else(|| invalid("missing writer delta"))?,
        );
        values.extend_from_slice(&self.queries.changes);
        values.push((
            "limits".into(),
            self.limits
                .clone()
                .ok_or_else(|| invalid("missing limits"))?,
        ));
        values.push(("headers".into(), self.current_headers()?));
        Ok(())
    }
}
