//! `hoglint_native`: the Python binding of the native link. A thin shell: it converts arguments,
//! releases the GIL for the heavy calls and hands out compact results. All semantics live in
//! `hoglint_facts::link`.
//!
//! A `Link` is an opaque handle on one linked snapshot. Bulk results cross as `bytes` of
//! little-endian u32 edge ids; Python builds Edge objects only for the ids it asks for.
//!
//! Each concern adds its own `#[pymethods] impl Link` block in its own module:
//! - `link`: building a link, the snapshot's records and the edges as tuples;
//! - `queries`: edge ids by kind, origin, source module and spelling, for packs;
//! - `evaluator`: the `Rules` of one run: labels, and edge rules judged per edge;
//! - `resolver`: name resolution and class ancestry, for packs;
//! - `focused`: what a focused check reads before its views are installed, and its index's parts.

mod answers;
mod blobs;
mod evaluator;
mod factdb;
mod focused;
mod link;
mod queries;
mod resolver;

use link::{Link, link_blobs, link_jsonl, module_names};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use std::collections::HashMap;
use std::sync::{Arc, Mutex, OnceLock};

/// The binding's call protocol. Bump it when a call's shape or meaning changes.
const PROTOCOL: u32 = 3;

pub(crate) type Pair = (String, String);
pub(crate) type HitTuple = (&'static str, Vec<Pair>);

pub(crate) fn ids_bytes<'py>(py: Python<'py>, ids: &[u32]) -> Bound<'py, PyBytes> {
    let mut raw = Vec::with_capacity(ids.len() * 4);
    for id in ids {
        raw.extend_from_slice(&id.to_le_bytes());
    }
    PyBytes::new(py, &raw)
}

/// The process's rayon pool of `threads` threads (0: every core), made at the first ask. A check
/// asks for a pool several times per link, and a new pool starts its threads each time.
pub(crate) fn shared_pool(threads: usize) -> Result<Arc<rayon::ThreadPool>, String> {
    static POOLS: OnceLock<Mutex<HashMap<usize, Arc<rayon::ThreadPool>>>> = OnceLock::new();
    let mut pools = POOLS
        .get_or_init(Mutex::default)
        .lock()
        .map_err(|e| e.to_string())?;
    if let Some(pool) = pools.get(&threads) {
        return Ok(Arc::clone(pool));
    }
    let pool = rayon::ThreadPoolBuilder::new()
        .num_threads(threads)
        .build()
        .map_err(|e| e.to_string())?;
    let pool = Arc::new(pool);
    pools.insert(threads, Arc::clone(&pool));
    Ok(pool)
}

/// A Python error carrying `error`'s text.
pub(crate) fn invalid(error: impl ToString) -> PyErr {
    PyValueError::new_err(error.to_string())
}

/// The core's page reader over a Python callable that gives a page's bytes by its number; a
/// page it cannot give, or no callable, reads as missing.
pub(crate) fn page_loader<'a>(
    load: Option<&'a Bound<'_, PyAny>>,
) -> impl Fn(u32) -> Option<Vec<u8>> + 'a {
    move |i| load?.call1((i,)).ok()?.extract().ok()
}

/// Numbered pages as Python bytes.
pub(crate) fn numbered_bytes<'py>(
    py: Python<'py>,
    rows: &[(u32, Vec<u8>)],
) -> Vec<(u32, Bound<'py, PyBytes>)> {
    rows.iter()
        .map(|(i, data)| (*i, PyBytes::new(py, data)))
        .collect()
}

pub(crate) fn ids_from(raw: &[u8]) -> PyResult<Vec<u32>> {
    let (chunks, rest) = raw.as_chunks::<4>();
    if !rest.is_empty() {
        return Err(PyValueError::new_err("edge ids must be little-endian u32s"));
    }
    Ok(chunks.iter().map(|c| u32::from_le_bytes(*c)).collect())
}

/// The use reading's inventory of one module's source (`hoglint_facts::inventory`): each
/// module-level or class-body binding identity as (the class's dotted name, empty for the module;
/// the name); None when the source does not parse. For the test against `CPython`'s `symtable`.
#[pyfunction]
fn inventory(source: &[u8]) -> Option<Vec<(String, String)>> {
    hoglint_facts::inventory(source)
}

#[pymodule]
fn hoglint_native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<Link>()?;
    module.add_class::<answers::Sections>()?;
    module.add_class::<link::Staged>()?;
    module.add_class::<evaluator::Rules>()?;
    module.add_class::<evaluator::Prepared>()?;
    module.add_class::<evaluator::PathLabels>()?;
    module.add_function(wrap_pyfunction!(link_jsonl, module)?)?;
    module.add_function(wrap_pyfunction!(link_blobs, module)?)?;
    module.add_function(wrap_pyfunction!(link::blob_interfaces, module)?)?;
    module.add_function(wrap_pyfunction!(inventory, module)?)?;
    module.add_function(wrap_pyfunction!(module_names, module)?)?;
    let kinds: Vec<&str> = hoglint_facts::link::trace::Kind::ALL
        .iter()
        .map(|kind| kind.name())
        .collect();
    module.add("TRACE_KINDS", kinds)?;
    module.add("FACTS_ID", hoglint_facts::FACTS_ID)?;
    module.add("NATIVE_ID", hoglint_facts::NATIVE_ID)?;
    module.add("PROTOCOL", PROTOCOL)?;
    module.add("FACT_LAYOUT", factdb::LAYOUT)?;
    module.add("NO_PLACE", hoglint_facts::link::rules::NO_PLACE)?;
    let flags: HashMap<&str, u32> = hoglint_facts::flags::NAMED.into_iter().collect();
    module.add("STATEMENT_FLAGS", flags)?;
    module.add(
        "CONTEXT_NAMES",
        hoglint_facts::link::scope::CONTEXT_NAMES.to_vec(),
    )?;
    let callees: HashMap<&str, usize> = queries::CALLEE_FIELDS.into_iter().collect();
    module.add("CALLEE_FIELDS", callees)?;
    Ok(())
}
