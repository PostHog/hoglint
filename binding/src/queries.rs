//! Edge ids by kind, by resolved origin, by source module and by spelling: the queries packs
//! select their candidates with.

use crate::link::Link;
use crate::{HitTuple, Pair, ids_bytes, ids_from};
use hoglint_facts::link::facts::{FileFacts, V};
use hoglint_facts::link::intern::{EMPTY, Sid};
use hoglint_facts::link::resolve::Ent;
use pyo3::exceptions::{PyKeyError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyList, PyString};
use regex::Regex;
use rustc_hash::{FxHashMap, FxHashSet};
use serde_json::value::RawValue;
use std::cell::RefCell;

/// (kind, path, line, column, surface, targets) of a finding's witness edge.
type WitnessRow<'py> = (
    Bound<'py, PyString>,
    Bound<'py, PyString>,
    u32,
    u32,
    Bound<'py, PyString>,
    Vec<String>,
);

type DiscoveryRow = (
    usize,
    Vec<String>,
    Vec<Pair>,
    Vec<(i32, u32, u32, u32, (String, Option<HitTuple>, bool))>,
);

pub(crate) type CallRows = FxHashMap<String, Vec<(u32, usize)>>;

/// Where each call kind's JSON rows hold the callee; Python reads it as `CALLEE_FIELDS`.
pub(crate) const CALLEE_FIELDS: [(&str, usize); 2] = [("calls", 5), ("callees", 2)];

fn callee_position(kind: &str) -> PyResult<usize> {
    CALLEE_FIELDS
        .iter()
        .find(|(name, _)| *name == kind)
        .map(|&(_, at)| at)
        .ok_or_else(|| PyValueError::new_err(format!("{kind} is not a call kind")))
}

#[pymethods]
impl Link {
    /// Edge ids of one kind, core and pack, in graph order, as little-endian u32 bytes.
    fn ids_of_kind<'py>(&mut self, py: Python<'py>, kind: &str) -> Bound<'py, PyBytes> {
        let Some(kind) = self.inner.kind_sid(kind) else {
            return ids_bytes(py, &[]);
        };
        ids_bytes(py, self.inner.pack_ids_of_kind(kind))
    }

    /// Edges of `kind` whose resolved origin is one of `targets` ((module, symbol) pairs).
    fn ids_to<'py>(
        &mut self,
        py: Python<'py>,
        kind: &str,
        targets: Vec<Pair>,
    ) -> Bound<'py, PyBytes> {
        let Some(kind) = self.inner.kind_sid(kind) else {
            return ids_bytes(py, &[]);
        };
        let targets: Vec<Ent> = targets
            .iter()
            .filter_map(|(m, s)| self.known_ent(m, s))
            .collect();
        if targets.is_empty() {
            return ids_bytes(py, &[]);
        }
        ids_bytes(py, &self.inner.pack_ids_to(kind, &targets))
    }

    /// Edges of `kind` from one source module.
    fn ids_from<'py>(&mut self, py: Python<'py>, kind: &str, module: &str) -> Bound<'py, PyBytes> {
        let Some(kind) = self.inner.kind_sid(kind) else {
            return ids_bytes(py, &[]);
        };
        let Some(module) = self.inner.core.it.get(module) else {
            return ids_bytes(py, &[]);
        };
        // On a frozen link the index by source module is built: this builds nothing.
        ids_bytes(py, self.inner.pack_ids_from(kind, module))
    }

    /// Source modules of `kind`, in the order their first edge appears.
    fn source_modules(&mut self, kind: &str) -> Vec<String> {
        let Some(kind) = self.inner.kind_sid(kind) else {
            return Vec::new();
        };
        // On a frozen link the index by source module is built: this builds nothing.
        let modules = self.inner.pack_source_modules(kind).to_vec();
        let it = &self.inner.core.it;
        modules.iter().map(|&m| it.s(m).to_string()).collect()
    }

    /// Edges of `kind` whose surface's last dotted part is one of `names`, resolved or not.
    fn ids_spelled<'py>(
        &mut self,
        py: Python<'py>,
        kind: &str,
        names: Vec<String>,
    ) -> Bound<'py, PyBytes> {
        let Some(kind) = self.inner.kind_sid(kind) else {
            return ids_bytes(py, &[]);
        };
        ids_bytes(py, &self.inner.pack_ids_spelled(kind, &names))
    }
}

/// Whether a value tree holds a string `found` accepts: a chain, a string's text, an
/// attribute name or a callee.
fn value_mentions(value: &V, found: &impl Fn(Sid) -> bool) -> bool {
    match value {
        V::Null | V::Scalar | V::Other => false,
        V::Chain(s) | V::Opaque(s) => found(*s),
        V::Str(s, parsed) => {
            found(*s) || parsed.as_deref().is_some_and(|p| value_mentions(p, found))
        }
        V::Call(inner, _, _) | V::Star(inner) | V::Unary(inner) => value_mentions(inner, found),
        V::Compare(first, rest) => {
            value_mentions(first, found) || rest.iter().any(|item| value_mentions(item, found))
        }
        V::Attr(inner, name) => value_mentions(inner, found) || found(*name),
        V::Sub(a, b) | V::Bin(_, a, b) => value_mentions(a, found) || value_mentions(b, found),
        V::Tuple(items) | V::List(items) | V::Set(items) | V::BoolOp(items) => {
            items.iter().any(|item| value_mentions(item, found))
        }
        V::Dict(pairs) => pairs.iter().any(|(key, value)| {
            key.as_ref().is_some_and(|key| value_mentions(key, found))
                || value_mentions(value, found)
        }),
    }
}

/// Whether a record's rows of `kind` hold a string `matches` accepts, an interned one through
/// `sid`; None for a kind the link does not decode.
fn kind_mentions(
    facts: &FileFacts,
    kind: &str,
    sid: &impl Fn(Sid) -> bool,
    matches: &impl Fn(&str) -> bool,
) -> Option<bool> {
    let found = match kind {
        "imports" => facts.imports.iter().any(|row| {
            row.target
                .into_iter()
                .chain(row.name)
                .chain(row.asname)
                .any(sid)
        }),
        "defs" => facts.defs.iter().any(|def| {
            sid(def.n)
                || def
                    .bases
                    .iter()
                    .chain(&def.dec)
                    .any(|v| value_mentions(v, &sid))
                || def.params.iter().any(|param| {
                    sid(param.name)
                        || param
                            .annotation
                            .as_ref()
                            .is_some_and(|a| value_mentions(a, &sid))
                })
                || def
                    .ret
                    .as_ref()
                    .is_some_and(|ret| value_mentions(ret, &sid))
        }),
        "refs" => facts
            .refs
            .iter()
            .any(|row| sid(row.name) || matches(&row.chain) || matches(&row.up)),
        "uses" => facts.uses.iter().any(|row| sid(row.root) || sid(row.attrs)),
        "callees" => facts.callees.iter().any(|row| sid(row.text)),
        "names" => facts.names.iter().any(|row| sid(row.text)),
        "tags" => facts.tags.iter().any(|row| sid(row.name)),
        "calls" => facts.calls.iter().any(|row| matches(&row.callee)),
        _ => return None,
    };
    Some(found)
}

/// One pattern for the words of a mention query: a string that ends in one of `ending`, or
/// holds one of `inside`. None when there are no words, which nothing matches.
fn words_pattern(ending: &[String], inside: &[String]) -> PyResult<Option<Regex>> {
    let alternation = |words: &[String]| {
        let escaped: Vec<String> = words.iter().map(|word| regex::escape(word)).collect();
        escaped.join("|")
    };
    let mut parts = Vec::new();
    if !ending.is_empty() {
        parts.push(format!("(?:{})\\z", alternation(ending)));
    }
    if !inside.is_empty() {
        parts.push(format!("(?:{})", alternation(inside)));
    }
    if parts.is_empty() {
        return Ok(None);
    }
    Regex::new(&parts.join("|"))
        .map(Some)
        .map_err(|e| PyValueError::new_err(e.to_string()))
}

impl Link {
    /// `mentions` with `seen`, the answer for each interned string the pattern met before:
    /// names repeat across files, so each one is matched once.
    fn mentions_with(
        &self,
        file: usize,
        kinds: &[String],
        words: usize,
        seen: &mut FxHashMap<Sid, bool>,
    ) -> PyResult<bool> {
        let facts = self
            .inner
            .core
            .facts
            .files
            .get(file)
            .ok_or_else(|| PyKeyError::new_err(file))?;
        let Some(pattern) = &self.patterns[words] else {
            return Ok(false);
        };
        let it = &self.inner.core.it;
        let seen = RefCell::new(seen);
        let sid = |s: Sid| {
            *seen
                .borrow_mut()
                .entry(s)
                .or_insert_with(|| pattern.is_match(it.s(s)))
        };
        let matches = |text: &str| pattern.is_match(text);
        for kind in kinds {
            self.rows_of(kind)?;
            match kind_mentions(facts, kind, &sid, &matches) {
                Some(true) => return Ok(true),
                Some(false) => {}
                None => {
                    return Err(PyValueError::new_err(format!(
                        "the link does not read {kind} rows"
                    )));
                }
            }
        }
        Ok(false)
    }

    /// One posting per terminal spelling. Keep positions so a union
    /// restores file and source order even for repeated rows.
    fn call_rows(&self, kind: &str) -> CallRows {
        let mut rows = CallRows::default();
        for file in self.analyzed_files() {
            let facts = &self.inner.core.facts.files[file];
            let mut add = |pos, callee: &str| {
                let name = callee.rsplit('.').next().unwrap_or("");
                if let Some(list) = rows.get_mut(name) {
                    list.push((file as u32, pos));
                } else {
                    rows.insert(name.to_owned(), vec![(file as u32, pos)]);
                }
            };
            if kind == "calls" {
                for (i, row) in facts.calls.iter().enumerate() {
                    add(i, &row.callee);
                }
            } else {
                for (i, row) in facts.callees.iter().enumerate() {
                    add(i, self.inner.core.it.s(row.text));
                }
            }
        }
        rows
    }

    /// The analyzed files' ids, in fact order.
    fn analyzed_files(&self) -> Vec<usize> {
        (0..self.inner.core.facts.files.len())
            .filter(|file| self.inner.scope_of_file.contains_key(&(*file as u32)))
            .collect()
    }

    /// The JSON text of the rows at `positions` of a record's `kind` list.
    fn json_rows<'py>(
        &self,
        py: Python<'py>,
        file: usize,
        kind: &str,
        positions: &[usize],
    ) -> PyResult<Vec<Bound<'py, PyBytes>>> {
        let fail = |e: serde_json::Error| PyValueError::new_err(format!("{kind} rows: {e}"));
        let Some(text) = self.raw_value(file, kind)? else {
            return Ok(Vec::new());
        };
        let rows: Vec<&RawValue> = serde_json::from_slice(&text).map_err(fail)?;
        positions
            .iter()
            .map(|&at| {
                let row = rows
                    .get(at)
                    .ok_or_else(|| PyValueError::new_err(format!("{kind} has no row {at}")))?;
                Ok(PyBytes::new(py, row.get().as_bytes()))
            })
            .collect()
    }
}

#[pymethods]
impl Link {
    /// Nonempty rename scopes use the complete link. Make one ordered
    /// posting before expanding edge objects for the coupling rules.
    fn scoped_edges(&self, scope: Vec<String>) -> Vec<u32> {
        let link = &self.inner;
        let modules = scope
            .iter()
            .filter_map(|m| link.core.it.get(m))
            .collect::<FxHashSet<_>>();
        (0..link.edges.len() as u32)
            .filter(|&id| {
                modules.contains(&link.module_of_edge(id))
                    || link
                        .edges
                        .targets_of(id)
                        .iter()
                        .any(|target| modules.contains(&target.m))
            })
            .collect()
    }
    fn files_with_rows(&self, kind: &str) -> PyResult<Vec<u32>> {
        self.rows_of(kind)?;
        Ok(self
            .inner
            .scopes
            .iter()
            .filter(|s| {
                if self.sparse() && kind == "mentions" {
                    self.queries.mentions(s.file as usize)
                } else {
                    self.inner.core.facts.has_rows(s.file as usize, kind)
                }
            })
            .map(|s| s.file)
            .collect())
    }

    /// Discover callers without materializing arguments. An added alias
    /// can select a different row in an already selected file.
    fn call_positions(&mut self, kind: &str, names: Vec<String>) -> PyResult<Vec<(u32, usize)>> {
        self.rows()?;
        callee_position(kind)?;
        self.rows_of(kind)?;
        if self.sparse() {
            return Ok(self.queries.hits(usize::from(kind == "callees"), &names));
        }
        if !self.calls.contains_key(kind) {
            self.calls.insert(kind.into(), self.call_rows(kind));
        }
        let index = &self.calls[kind];
        let mut hits = Vec::new();
        for name in names.into_iter().collect::<FxHashSet<_>>() {
            if let Some(rows) = index.get(&name) {
                hits.extend_from_slice(rows);
            }
        }
        hits.sort_unstable();
        Ok(hits)
    }

    /// Rows of a call kind (`calls`, `callees`) in the analyzed files whose callee's last dotted
    /// name is one of `names`, resolved or not: (file id, the row's JSON text) in fact order. The
    /// callees are matched on the link's own rows; only the files with a match read JSON text.
    fn rows_named<'py>(
        &mut self,
        py: Python<'py>,
        kind: &str,
        names: Vec<String>,
    ) -> PyResult<Vec<(u32, Bound<'py, PyBytes>)>> {
        let hits = self.call_positions(kind, names)?;
        let mut out = Vec::with_capacity(hits.len());
        for rows in hits.chunk_by(|a, b| a.0 == b.0) {
            let file = rows[0].0;
            let positions: Vec<_> = rows.iter().map(|&(_, i)| i).collect();
            for row in self.json_rows(py, file as usize, kind, &positions)? {
                out.push((file, row));
            }
        }
        Ok(out)
    }

    fn import_probes(&self) -> usize {
        self.queries.probes
    }

    /// A named import added in a previously empty file can change a
    /// saved negative answer. Check only the current changed paths.
    fn import_spellings(&self, paths: Vec<String>) -> PyResult<FxHashSet<String>> {
        self.rows()?;
        let mut names = FxHashSet::default();
        for path in paths {
            if let Some(&i) = self.file_of.get(&path)
                && self.inner.scope_of_file.contains_key(&i)
            {
                for row in &self.inner.core.facts.files[i as usize].imports {
                    if let Some(name) = row.name {
                        names.insert(self.inner.core.it.s(name).to_string());
                    }
                }
            }
        }
        Ok(names)
    }

    /// `imports` rows in the analyzed files that import one of `names` by name (`from x import
    /// name`), in fact order: (file id, (scope, line, column, flags, module or None, level,
    /// name, asname or None)), from the link's own rows. The first call indexes every such row
    /// by name, so later calls cost only what they find.
    #[expect(
        clippy::type_complexity,
        reason = "the row shape the Python side reads"
    )]
    fn import_rows_named(
        &mut self,
        names: Vec<String>,
    ) -> PyResult<
        Vec<(
            u32,
            (
                i32,
                u32,
                u32,
                u32,
                Option<String>,
                u32,
                String,
                Option<String>,
            ),
        )>,
    > {
        self.rows()?;
        let found = if self.sparse() {
            let rows = self.queries.importing(&names)?;
            let files = &self.inner.core.facts.files;
            let paths = rows
                .iter()
                .filter(|(i, _)| files[*i as usize].pending())
                .map(|(i, _)| files[*i as usize].path.to_string())
                .collect::<std::collections::BTreeSet<_>>();
            if paths.len() > 1 {
                self.prefetch_queries(paths)?;
            }
            rows
        } else {
            if self.import_names.is_none() {
                self.import_names = Some(self.inner.imports_by_name());
            }
            let index = self.import_names.as_ref().expect("built");
            let it = &self.inner.core.it;
            let mut found: Vec<(u32, u32)> = names
                .iter()
                .filter_map(|name| it.get(name))
                .filter_map(|name| index.get(&name))
                .flatten()
                .copied()
                .collect();
            found.sort_unstable();
            found.dedup();
            found
        };
        let it = &self.inner.core.it;
        let text = |sid: Option<Sid>| sid.map(|s| it.s(s).to_string());
        let files = &self.inner.core.facts.files;
        Ok(found
            .into_iter()
            .map(|(file, at)| {
                let row = &files[file as usize].imports[at as usize];
                let name = row
                    .name
                    .map_or(String::new(), |name| it.s(name).to_string());
                let fields = (
                    row.scope,
                    row.line,
                    row.col,
                    row.flags,
                    text(row.target),
                    row.level,
                    name,
                    text(row.asname),
                );
                (file, fields)
            })
            .collect())
    }

    /// The module each import of a file names (`Link::imported_modules`), in row order.
    fn imported_modules(&mut self, file: usize) -> PyResult<Vec<String>> {
        self.rows()?;
        if file >= self.inner.core.facts.files.len() {
            return Err(PyKeyError::new_err(file));
        }
        if self.sparse() {
            return self.queries.imported(&mut self.inner, file);
        }
        let found = self.inner.imported_modules(file);
        let it = &self.inner.core.it;
        Ok(found.into_iter().map(|s| it.s(s).to_string()).collect())
    }

    /// `uses` rows with attributes whose root a first-party import binds and whose chain
    /// resolves to a class among `targets` (`Link::uses_to`): (scope, at scope, line, column,
    /// count, (surface, hit, local)) in scope order.
    #[expect(
        clippy::type_complexity,
        reason = "the row shape the Python side reads"
    )]
    fn uses_to(
        &mut self,
        targets: Vec<Pair>,
    ) -> PyResult<Vec<(u32, i32, u32, u32, u32, (String, Option<HitTuple>, bool))>> {
        self.rows_of("uses")?;
        let wanted = targets
            .iter()
            .filter_map(|(m, s)| self.known_ent(m, s))
            .collect();
        let found = self.inner.uses_to(&wanted);
        Ok(found
            .into_iter()
            .map(|hit| {
                let lookup = self.lookup(hit.found);
                (hit.scope, hit.at, hit.line, hit.col, hit.count, lookup)
            })
            .collect())
    }

    /// Registers the words of a mention query: a string that ends in one of `ending`, or holds
    /// one of `inside`. Returns the id `mentions` takes, so a pack that asks with the same
    /// words file after file compiles them once.
    fn words(&mut self, ending: Vec<String>, inside: Vec<String>) -> PyResult<usize> {
        self.patterns.push(words_pattern(&ending, &inside)?);
        self.matched.push(FxHashMap::default());
        Ok(self.patterns.len() - 1)
    }

    /// Whether a record's rows of any of `kinds` hold a string the registered `words` match,
    /// read off the link's own rows: what a pack's text prefilter asks. Kinds the link does not
    /// decode raise.
    fn mentions(&mut self, file: usize, kinds: Vec<String>, words: usize) -> PyResult<bool> {
        self.rows()?;
        let mut seen = std::mem::take(
            self.matched
                .get_mut(words)
                .ok_or_else(|| PyKeyError::new_err(words))?,
        );
        let found = self.mentions_with(file, &kinds, words, &mut seen);
        self.matched[words] = seen;
        found
    }

    /// The fact cache key of each record in fact order: the blob oid of a repo file, the content
    /// hash of a third-party file, None for a file that could not be read or a JSONL input. What
    /// a pack keys a per-file cache on.
    fn blob_keys(&self) -> Vec<Option<String>> {
        self.keys.clone()
    }

    /// Columns of edges `ids`, one list per name in `names` with a value per edge: `path`,
    /// `module`, `scope`, `line`, `column`, `surface`, `target_module` (None without a target),
    /// `target_symbol`, `producer`, or `attr:<name>` ("" without it). Only these cross, with
    /// no Edge made: a pack's projected candidate batch.
    fn columns<'py>(
        &self,
        py: Python<'py>,
        ids: &[u8],
        names: Vec<String>,
    ) -> PyResult<Vec<Bound<'py, PyList>>> {
        let ids = ids_from(ids)?;
        let link = &self.inner;
        let it = &link.core.it;
        if let Some(&bad) = ids.iter().find(|&&id| id as usize >= link.edges.len()) {
            return Err(PyKeyError::new_err(bad));
        }
        let mut strings: FxHashMap<Sid, Bound<'py, PyString>> = FxHashMap::default();
        let mut text = |sid: Sid| -> Bound<'py, PyAny> {
            strings
                .entry(sid)
                .or_insert_with(|| PyString::new(py, it.s(sid)))
                .clone()
                .into_any()
        };
        let mut paths: FxHashMap<u32, Bound<'py, PyString>> = FxHashMap::default();
        let mut out = Vec::with_capacity(names.len());
        for name in &names {
            let attr = name.strip_prefix("attr:").map(|key| it.get(key));
            let mut values: Vec<Bound<'py, PyAny>> = Vec::with_capacity(ids.len());
            for &id in &ids {
                let edges = &link.edges;
                let value = match (name.as_str(), attr) {
                    (_, Some(key)) => {
                        let found =
                            key.and_then(|key| edges.attrs_with(id).find(|(k, _)| *k == key));
                        text(found.map_or(EMPTY, |&(_, v)| v))
                    }
                    ("path", _) => paths
                        .entry(link.file_key(id))
                        .or_insert_with(|| PyString::new(py, link.path_of_edge(id)))
                        .clone()
                        .into_any(),
                    ("module", _) => text(link.site_of(id).0),
                    ("scope", _) => text(link.site_of(id).1),
                    ("line", _) => link.line_col(id).0.into_pyobject(py)?.into_any(),
                    ("column", _) => link.line_col(id).1.into_pyobject(py)?.into_any(),
                    ("surface", _) => text(edges.surface_of(id)),
                    ("target_module", _) => match edges.target_of(id) {
                        Some(target) => text(target.m),
                        None => py.None().into_bound(py),
                    },
                    ("target_symbol", _) => {
                        text(edges.target_of(id).map_or(EMPTY, |target| target.s))
                    }
                    ("producer", _) => text(edges.producer_of(id)),
                    (other, _) => {
                        return Err(PyValueError::new_err(format!("no edge column {other}")));
                    }
                };
                values.push(value);
            }
            out.push(PyList::new(py, values)?);
        }
        Ok(out)
    }

    /// A witness is reusable only when every stored field, including the
    /// resolved target order and the physical site, is unchanged. The last
    /// byte separately identifies the exception scope; handles are run-local.
    fn witness_keys<'py>(&self, py: Python<'py>, ids: &[u8]) -> PyResult<Bound<'py, PyBytes>> {
        use hoglint_facts::link::scope::ctx;
        use sha2::{Digest, Sha256};
        fn text(h: &mut Sha256, value: &str) {
            h.update(value.len().to_le_bytes());
            h.update(value.as_bytes());
        }
        let link = &self.inner;
        let it = &link.core.it;
        let edges = &link.edges;
        let ids = ids_from(ids)?;
        let mut out = Vec::with_capacity(ids.len() * 33);
        for id in ids {
            if id as usize >= edges.len() {
                return Err(PyKeyError::new_err(id));
            }
            let mut h = Sha256::new();
            text(&mut h, it.s(edges.kind_of(id)));
            text(&mut h, link.path_of_edge(id));
            let (line, col) = link.line_col(id);
            h.update(line.to_le_bytes());
            h.update(col.to_le_bytes());
            text(&mut h, it.s(edges.surface_of(id)));
            // The same key guards wording. Templates can interpolate
            // attributes that are absent from the raw witness row.
            h.update(edges.targets_of(id).len().to_le_bytes());
            for &(k, v) in edges.attrs_with(id) {
                text(&mut h, it.s(k));
                text(&mut h, it.s(v));
            }
            for target in edges.targets_of(id) {
                text(&mut h, it.s(target.m));
                text(&mut h, it.s(target.s));
            }
            out.extend_from_slice(&h.finalize());
            out.push(u8::from(edges.seen_ctx(id) & ctx::TEST != 0));
        }
        Ok(PyBytes::new(py, &out))
    }

    /// What a stored summary keeps of each edge `ids` names as a finding's witness
    /// (`ledger.records.WitnessRecord`): (kind, path, line, column, surface, targets written as
    /// `EntityId` writes them), with no Edge made.
    fn witness_rows<'py>(&self, py: Python<'py>, ids: &[u8]) -> PyResult<Vec<WitnessRow<'py>>> {
        let ids = ids_from(ids)?;
        let link = &self.inner;
        let it = &link.core.it;
        let mut strings: FxHashMap<Sid, Bound<'py, PyString>> = FxHashMap::default();
        let mut text = |sid: Sid| {
            strings
                .entry(sid)
                .or_insert_with(|| PyString::new(py, it.s(sid)))
                .clone()
        };
        let mut paths: FxHashMap<u32, Bound<'py, PyString>> = FxHashMap::default();
        let mut out = Vec::with_capacity(ids.len());
        for id in ids {
            if let Some((kind, file, line, col, surface, targets)) = link.binding_site(id) {
                let path = paths
                    .entry(file)
                    .or_insert_with(|| {
                        PyString::new(py, &link.core.facts.files[file as usize].path)
                    })
                    .clone();
                let names = targets.iter().map(|&t| link.core.ent_text(t)).collect();
                out.push((text(kind), path, line, col, text(surface), names));
                continue;
            }
            let edges = &link.edges;
            if id as usize >= edges.len() {
                return Err(PyKeyError::new_err(id));
            }
            let path = paths
                .entry(link.file_key(id))
                .or_insert_with(|| PyString::new(py, link.path_of_edge(id)))
                .clone();
            let (line, column) = link.line_col(id);
            let targets = edges
                .targets_of(id)
                .iter()
                .map(|target| match target.s {
                    EMPTY => it.s(target.m).to_string(),
                    symbol => format!("{}.{}", it.s(target.m), it.s(symbol)),
                })
                .collect();
            out.push((
                text(edges.kind_of(id)),
                path,
                line,
                column,
                text(edges.surface_of(id)),
                targets,
            ));
        }
        Ok(out)
    }

    /// Working tree files whose bytes did not hash to the snapshot's oid when the run read them:
    /// they changed during the run, so no fact entry was stored for them, and no run summary of
    /// this run may be stored either.
    fn drifted(&self) -> Vec<String> {
        self.drifted.clone()
    }

    /// Classes the analyzed modules' own source defines at module level whose MRO holds
    /// `qualified` (the class itself included), as (module, symbol) in scope order and table
    /// order: `is_subclass` asked of every class at once.
    fn subclasses(&mut self, qualified: &str) -> PyResult<Vec<Pair>> {
        self.rows()?;
        let qualified = self.sid(qualified);
        let mut seen: FxHashSet<Sid> = FxHashSet::default();
        let mut out = Vec::new();
        for owner in 0..self.inner.scopes.len() {
            let module = self.inner.scopes[owner].module;
            if seen.insert(module) {
                let classes = self.inner.local_subclasses(module, qualified);
                out.extend(classes.into_iter().map(|class| self.pair(class)));
            }
        }
        Ok(out)
    }

    /// One row per subscribed owner, including owners with empty answers.
    #[pyo3(signature=(qualified,models,owners))]
    fn discover(
        &mut self,
        qualified: Option<&str>,
        models: Vec<Pair>,
        owners: Option<Vec<usize>>,
    ) -> PyResult<Vec<DiscoveryRow>> {
        self.rows()?;
        let limit = self.inner.scopes.len();
        let selected = owners.unwrap_or_else(|| {
            let mut seen = FxHashSet::default();
            (0..limit)
                .filter(|&i| qualified.is_none() || seen.insert(self.inner.scopes[i].module))
                .collect()
        });
        if selected.iter().any(|&i| i >= limit) {
            return Err(PyValueError::new_err("bad discovery owner"));
        }
        let sparse = self.sparse();
        if sparse && selected.len() > 1 {
            self.seed_discovery(&selected, qualified.is_some())?;
        }
        let targets = models.iter().map(|(m, s)| self.ent(m, s)).collect();
        let base = qualified.map(|s| self.sid(s));
        let queries = &self.queries;
        Ok(self.inner.discovery(|link| {
            let mut out = Vec::new();
            for i in selected {
                link.core.rec.enter(i, limit);
                let mut classes = Vec::new();
                let mut uses = Vec::new();
                let mut origins = FxHashSet::default();
                if sparse && queries.candidate(link, i, base.is_some()).is_none() {
                    // Keep the owner subscription even for an empty answer.
                } else if let Some(q) = base {
                    let local = link.local_subclasses(link.scopes[i].module, q);
                    let it = &link.core.it;
                    classes.extend(
                        local
                            .iter()
                            .map(|e| (it.s(e.m).to_owned(), it.s(e.s).to_owned())),
                    );
                } else {
                    let found = link.aggregate_in(i, &targets, &mut origins);
                    let core = &link.core;
                    let it = &core.it;
                    for row in found {
                        let hit = row.found.hit.map(|id| {
                            let chain = core
                                .chain(id)
                                .iter()
                                .map(|e| (it.s(e.m).to_owned(), it.s(e.s).to_owned()))
                                .collect();
                            (core.kind(id).name(), chain)
                        });
                        uses.push((
                            row.at,
                            row.line,
                            row.col,
                            row.count,
                            (it.s(row.found.surface).to_owned(), hit, row.found.local),
                        ));
                    }
                }
                link.core.rec.leave();
                let mut reads = link.discovery_reads(i);
                let it = &link.core.it;
                reads.extend(
                    origins
                        .into_iter()
                        .map(|e| format!("\0target/{}\0{}", it.s(e.m), it.s(e.s))),
                );
                out.push((i, reads, classes, uses));
            }
            out
        }))
    }
}
