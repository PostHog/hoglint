//! Edge ids by kind, by resolved origin, by source module and by spelling: the queries packs
//! select their candidates with.

use crate::link::Link;
use crate::{HitTuple, Pair, ids_bytes, ids_from};
use hoglint_facts::link::facts::{FileFacts, V};
use hoglint_facts::link::intern::{EMPTY, Sid};
use hoglint_facts::link::resolve::{Binding, Ent};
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
        let link = &mut self.inner;
        ids_bytes(py, link.index.of_kind(&link.edges, kind))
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
        let targets: Vec<Ent> = targets.iter().map(|(m, s)| self.ent(m, s)).collect();
        let link = &mut self.inner;
        ids_bytes(py, &link.index.to_targets(&link.edges, kind, &targets))
    }

    /// Edges of `kind` from one source module.
    fn ids_from<'py>(&mut self, py: Python<'py>, kind: &str, module: &str) -> Bound<'py, PyBytes> {
        let Some(kind) = self.inner.kind_sid(kind) else {
            return ids_bytes(py, &[]);
        };
        let module = self.sid(module);
        ids_bytes(py, &self.inner.ids_from(kind, module))
    }

    /// Source modules of `kind`, in the order their first edge appears.
    fn source_modules(&mut self, kind: &str) -> Vec<String> {
        let Some(kind) = self.inner.kind_sid(kind) else {
            return Vec::new();
        };
        let modules = self.inner.source_modules(kind);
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
        let names: Vec<Sid> = names.iter().map(|name| self.sid(name)).collect();
        let link = &mut self.inner;
        ids_bytes(
            py,
            &link
                .index
                .spelled(&mut link.core.it, &link.edges, kind, &names),
        )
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
    /// Rows of a call kind (`calls`, `callees`) in the analyzed files whose callee's last dotted
    /// name is one of `names`, resolved or not: (file id, the row's JSON text) in fact order. The
    /// callees are matched on the link's own rows; only the files with a match read JSON text.
    fn rows_named<'py>(
        &self,
        py: Python<'py>,
        kind: &str,
        names: Vec<String>,
    ) -> PyResult<Vec<(u32, Bound<'py, PyBytes>)>> {
        self.rows()?;
        callee_position(kind)?;
        self.rows_of(kind)?;
        let wanted: FxHashSet<&str> = names.iter().map(String::as_str).collect();
        let last = |callee: &str| wanted.contains(callee.rsplit('.').next().unwrap_or(""));
        let it = &self.inner.core.it;
        let mut out = Vec::new();
        for file in self.analyzed_files() {
            let facts = &self.inner.core.facts.files[file];
            let positions: Vec<usize> = if kind == "calls" {
                facts
                    .calls
                    .iter()
                    .enumerate()
                    .filter(|(_, r)| last(&r.callee))
                    .map(|(at, _)| at)
                    .collect()
            } else {
                facts
                    .callees
                    .iter()
                    .enumerate()
                    .filter(|(_, r)| last(it.s(r.text)))
                    .map(|(at, _)| at)
                    .collect()
            };
            if positions.is_empty() {
                continue;
            }
            for row in self.json_rows(py, file, kind, &positions)? {
                out.push((file as u32, row));
            }
        }
        Ok(out)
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
        let wanted = targets.iter().map(|(m, s)| self.ent(m, s)).collect();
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

    /// What a stored summary keeps of each edge `ids` names as a finding's witness
    /// (`ledger.records.WitnessRecord`): (kind, path, line, column, surface, targets written as
    /// `EntityId` writes them), with no Edge made.
    fn witness_rows<'py>(&self, py: Python<'py>, ids: &[u8]) -> PyResult<Vec<WitnessRow<'py>>> {
        let ids = ids_from(ids)?;
        let link = &self.inner;
        let it = &link.core.it;
        if let Some(&bad) = ids.iter().find(|&&id| id as usize >= link.edges.len()) {
            return Err(PyKeyError::new_err(bad));
        }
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
            let edges = &link.edges;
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
        let modules: Vec<Sid> = self
            .inner
            .scopes
            .iter()
            .map(|scope| scope.module)
            .filter(|&module| seen.insert(module))
            .collect();
        let mut out = Vec::new();
        for module in modules {
            let core = &mut self.inner.core;
            let Some(id) = core.table(module) else {
                continue;
            };
            let classes: Vec<Sid> = core
                .table_at(id)
                .names
                .iter()
                .filter(|(_, binding)| matches!(binding, Binding::Class(_, false)))
                .map(|(name, _)| name)
                .collect();
            for name in classes {
                let class = Ent { m: module, s: name };
                if self.inner.core.is_subclass(class, qualified) {
                    out.push(self.pair(class));
                }
            }
        }
        Ok(out)
    }
}
