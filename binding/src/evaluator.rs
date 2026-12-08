//! Rule evaluation (`hoglint_facts::link::rules`): one `Rules` per run, made from a plan.

use crate::link::Link;
use crate::{ids_bytes, ids_from};
use hoglint_facts::link::rules::export::ExportRow;
use hoglint_facts::link::rules::labels::Typed;
use hoglint_facts::link::rules::path_labels::PathLabels as CorePathLabels;
use hoglint_facts::link::rules::plan::ProviderValuePlan;
use hoglint_facts::link::rules::reach::Found;
use hoglint_facts::link::rules::sources::{ConflictWords, EntityName, ExplainedRow};
use hoglint_facts::link::rules::value::{Truth, Value};
use hoglint_facts::link::rules::{EdgeOffer, NO_PLACE, Named, Rules as CoreRules, place_of};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use rustc_hash::FxHashMap;

/// The rows of a judged rule as columns, so Python makes no object per row: (edge ids,
/// destination indexes, judgment names, each row's judgment by place, distinct identities, each
/// row's identity by place, distinct modules, each row's source module by place, each row's
/// destination module by place, `WordColumns`). Per-row columns are little-endian u32s; a row
/// with no destination module has `NO_PLACE` there.
type JudgedColumns<'py> = (
    Bound<'py, PyBytes>,
    Bound<'py, PyBytes>,
    Vec<&'static str>,
    Bound<'py, PyBytes>,
    Vec<Vec<String>>,
    Bound<'py, PyBytes>,
    Vec<String>,
    Bound<'py, PyBytes>,
    Bound<'py, PyBytes>,
    WordColumns<'py>,
);

/// What a message names of each row (`Words`): (distinct texts, each row's source symbol,
/// destination symbol, label, unknown refs, offer and origin by place). A row with no symbol,
/// no offer or no origin has `NO_PLACE`.
type WordColumns<'py> = (
    Vec<String>,
    Bound<'py, PyBytes>,
    Bound<'py, PyBytes>,
    Bound<'py, PyBytes>,
    Bound<'py, PyBytes>,
    Bound<'py, PyBytes>,
    Bound<'py, PyBytes>,
);

/// One destination as `explain edge:` shows it: (symbol or None, module or None, [(selector
/// key, truth name)]).
type ExplainedTuple = (Option<String>, Option<String>, Vec<(String, &'static str)>);

/// A cycle row: (edge id, destination index, judgment name, the pair's groups or None, source
/// module, `NamedTuple` or None). A row has its words when Python words it alone, and for the
/// first row of each pair.
type PairTuple = (
    u32,
    u32,
    &'static str,
    Option<(String, String)>,
    String,
    Option<NamedTuple>,
);

/// What a reach or cycle row's message names (`Named`): (identity, destination module or None,
/// source symbol or None, destination symbol or None, label).
type NamedTuple = (
    Vec<String>,
    Option<String>,
    Option<String>,
    Option<String>,
    String,
);

/// What `explain` shows of a module's labels: (field rows, handout zones or None, (registry,
/// lifecycle) or None). See `sources::Explained`.
type ExplainedTuple2 = (Vec<ExplainedRow>, Option<Typed>, Option<(String, Typed)>);

/// Provider values Python hands over as JSON: per field, the value or null.
fn provided_values(text: &str) -> PyResult<Vec<Option<ProviderValuePlan>>> {
    serde_json::from_str(text).map_err(|error| {
        PyValueError::new_err(format!("provider values that do not parse: {error}"))
    })
}

/// A reach finding: (what, start module, path of (edge id, destination index), verdict,
/// `NamedTuple` of its last hop seen from the start, or None for "start"). What: "start" (path
/// empty), "unresolved", "unknown" or "denied". The verdict of a denied target is a truth's
/// name, "true" or "unknown"; None for anything else.
type FoundTuple = (
    &'static str,
    String,
    Vec<(u32, u32)>,
    Option<&'static str>,
    Option<NamedTuple>,
);

fn named_tuple(it: &hoglint_facts::link::intern::Interner, named: Named) -> NamedTuple {
    (
        named.identity,
        named.dst_module.map(|module| it.s(module).to_string()),
        named.words.src_symbol,
        named.words.dst_symbol,
        named.words.label,
    )
}

/// A module field's column: its distinct values as (type, items), and each module's place.
type ValueColumn<'py> = (Vec<Typed>, Bound<'py, PyBytes>);

/// An export rule's report, as data the rule's Python class words. A finding: ("finding",
/// symbol, module, label, trail, witness edge, ledgerable, unknown, identity, subject). A symbol
/// it cannot tell about: ("unknown", symbol, module, why code, trail, None, false, false, [],
/// detail). An import that did not resolve: ("unresolved", surface, module, "", [], None,
/// false, false, [], "").
type ExportTuple = (
    &'static str,
    String,
    String,
    String,
    Vec<String>,
    Option<u32>,
    bool,
    bool,
    Vec<String>,
    String,
);

/// The run's labels and compiled rules over one link.
#[pyclass(module = "hoglint_native", unsendable)]
pub(crate) struct Rules {
    link: Py<Link>,
    inner: CoreRules,
}

#[pymethods]
impl Rules {
    /// The module fields a Python provider sets that a plan's compiled rules, audiences, shapes,
    /// domains and levels read (D54): Python sends their columns in the plan it runs.
    #[staticmethod]
    fn reads(py: Python<'_>, link: Py<Link>, plan: &str) -> PyResult<Vec<String>> {
        let bound = link.bind(py).borrow();
        CoreRules::reads(&bound.inner, plan).map_err(PyValueError::new_err)
    }

    /// Reads the plan (JSON), labels every graph module and compiles every rule. Evaluation runs
    /// on the threads the link was built with.
    #[new]
    fn new(py: Python<'_>, link: Py<Link>, plan: &str) -> PyResult<Rules> {
        let inner = {
            let mut bound = link.bind(py).borrow_mut();
            let threads = bound.threads;
            CoreRules::new(&mut bound.inner, plan, threads).map_err(PyValueError::new_err)?
        };
        Ok(Rules { link, inner })
    }

    /// (destination index, offer or None, kept, unresolved) of each row rule `rule` judges at
    /// edge `edge` before its `offered` keeps some; empty for a rule with no `offered`
    /// (`explain edge:`).
    fn edge_offers(&self, py: Python<'_>, rule: usize, edge: u32) -> PyResult<Vec<EdgeOffer>> {
        let mut bound = self.link.bind(py).borrow_mut();
        self.inner
            .edge_offers(&mut bound.inner, rule, edge)
            .map_err(PyValueError::new_err)
    }

    /// Judges every rule among `rules` planned `judge` in one pass over the edges and holds the
    /// rows until `judge` asks for each rule's.
    fn prepare(&self, py: Python<'_>, rules: Vec<usize>) {
        let mut bound = self.link.bind(py).borrow_mut();
        self.inner.prepare(&mut bound.inner, &rules);
    }

    /// Every destination of every candidate edge rule `rule` does not judge clean, in rule order,
    /// as columns (`JudgedColumns`). A judgment travels by its name (`rules.base.Judgment`).
    fn judge<'py>(&self, py: Python<'py>, rule: usize) -> PyResult<JudgedColumns<'py>> {
        let mut bound = self.link.bind(py).borrow_mut();
        let rows = self
            .inner
            .judge(&mut bound.inner, rule)
            .map_err(PyValueError::new_err)?;
        let it = &bound.inner.core.it;
        let count = rows.len();
        let (mut edges, mut targets) = (Vec::with_capacity(count), Vec::with_capacity(count));
        let (mut judgment_at, mut identity_at) =
            (Vec::with_capacity(count), Vec::with_capacity(count));
        let (mut src_at, mut dst_at) = (Vec::with_capacity(count), Vec::with_capacity(count));
        let mut judgments = Vec::new();
        let mut judgment_places = FxHashMap::default();
        let mut identities = Vec::new();
        let mut identity_places = FxHashMap::default();
        let mut modules = Vec::new();
        let mut module_places = FxHashMap::default();
        let mut texts = Vec::new();
        let mut text_places = FxHashMap::default();
        let mut words: [Vec<u32>; 6] = std::array::from_fn(|_| Vec::with_capacity(count));
        for row in rows {
            let mut text_at = |text: Option<String>| match text {
                Some(text) => place_of(&mut text_places, &mut texts, text),
                None => NO_PLACE,
            };
            let found = row.words;
            words[0].push(text_at(found.src_symbol));
            words[1].push(text_at(found.dst_symbol));
            words[2].push(text_at(Some(found.label)));
            words[3].push(text_at(Some(found.unknown)));
            words[4].push(text_at(found.offer));
            words[5].push(text_at(found.origin));
            edges.push(row.edge);
            targets.push(row.target);
            judgment_at.push(place_of(
                &mut judgment_places,
                &mut judgments,
                row.judgment.name(),
            ));
            identity_at.push(place_of(
                &mut identity_places,
                &mut identities,
                row.identity,
            ));
            src_at.push(place_of(&mut module_places, &mut modules, row.src_module));
            dst_at.push(match row.dst_module {
                Some(module) => place_of(&mut module_places, &mut modules, module),
                None => NO_PLACE,
            });
        }
        Ok((
            ids_bytes(py, &edges),
            ids_bytes(py, &targets),
            judgments,
            ids_bytes(py, &judgment_at),
            identities,
            ids_bytes(py, &identity_at),
            modules
                .into_iter()
                .map(|module| it.s(module).to_string())
                .collect(),
            ids_bytes(py, &src_at),
            ids_bytes(py, &dst_at),
            (
                texts,
                ids_bytes(py, &words[0]),
                ids_bytes(py, &words[1]),
                ids_bytes(py, &words[2]),
                ids_bytes(py, &words[3]),
                ids_bytes(py, &words[4]),
                ids_bytes(py, &words[5]),
            ),
        ))
    }

    /// What cycle rule `rule` makes of each destination it cannot leave alone, in rule order:
    /// (edge id, destination index, judgment name, (source group, destination group) of a pair or
    /// None). Judgments: unresolved, unknown selection, a violation for a pair.
    fn pairs(&self, py: Python<'_>, rule: usize) -> PyResult<Vec<PairTuple>> {
        let mut bound = self.link.bind(py).borrow_mut();
        let rows = self
            .inner
            .pairs(&mut bound.inner, rule)
            .map_err(PyValueError::new_err)?;
        let it = &bound.inner.core.it;
        Ok(rows
            .into_iter()
            .map(|row| {
                (
                    row.edge,
                    row.target,
                    row.judgment.name(),
                    row.pair,
                    row.src_module
                        .map_or(String::new(), |module| it.s(module).to_string()),
                    row.named.map(|named| named_tuple(it, named)),
                )
            })
            .collect())
    }

    /// The identity of each (edge id, destination index) of cycle rule `rule` (`cycle_identities`).
    fn cycle_identities(
        &self,
        py: Python<'_>,
        rule: usize,
        steps: Vec<(u32, u32)>,
    ) -> PyResult<Vec<Vec<String>>> {
        let bound = self.link.bind(py).borrow();
        self.inner
            .cycle_identities(&bound.inner, rule, &steps)
            .map_err(PyValueError::new_err)
    }

    /// `explain edge:` of edge `edge` under rule `rule`, a rule over edges: per destination
    /// (symbol or None, module or None, [(selector key, truth name)]); None when the rule does not
    /// see the edge.
    fn explain_edge(
        &self,
        py: Python<'_>,
        rule: usize,
        edge: u32,
    ) -> PyResult<Option<Vec<ExplainedTuple>>> {
        let mut bound = self.link.bind(py).borrow_mut();
        let found = self
            .inner
            .explain_edge(&mut bound.inner, rule, edge)
            .map_err(PyValueError::new_err)?;
        Ok(found.map(|rows| {
            rows.into_iter()
                .map(|(symbol, module, truths)| {
                    let named = truths
                        .into_iter()
                        .map(|(name, truth)| (name, truth.name()))
                        .collect();
                    (symbol, module, named)
                })
                .collect()
        }))
    }

    /// The rendered values of `columns` (paths of edge refs) per destination of each edge of
    /// `edges` rule `rule` sees; None for an edge it does not see.
    fn edge_values(
        &self,
        py: Python<'_>,
        rule: usize,
        edges: Vec<u32>,
        columns: Vec<Vec<String>>,
    ) -> PyResult<Vec<Option<Vec<Vec<String>>>>> {
        let mut bound = self.link.bind(py).borrow_mut();
        self.inner
            .edge_values(&mut bound.inner, rule, &edges, &columns)
            .map_err(PyValueError::new_err)
    }

    /// The zones `module` hands out names from, as (type, items): "set", "unknown" or "none".
    fn handout_zones(&self, py: Python<'_>, module: &str) -> (&'static str, Vec<String>) {
        let bound = self.link.bind(py).borrow();
        match self.inner.handout_zones(&bound.inner, module) {
            Value::Unknown => ("unknown", Vec::new()),
            Value::Set(items) => ("set", items.iter().map(ToString::to_string).collect()),
            _ => ("none", Vec::new()),
        }
    }

    /// The search of reach rule `rule`, from every start module its `from` selects, in the order
    /// the search finds things.
    fn reach(&self, py: Python<'_>, rule: usize) -> PyResult<Vec<FoundTuple>> {
        let mut bound = self.link.bind(py).borrow_mut();
        let found = self
            .inner
            .reach(&mut bound.inner, rule)
            .map_err(PyValueError::new_err)?;
        let it = &bound.inner.core.it;
        Ok(found
            .into_iter()
            .map(|found| match found {
                Found::UnknownStart { module } => {
                    ("start", it.s(module).to_string(), Vec::new(), None, None)
                }
                Found::Unresolved {
                    source,
                    step,
                    named,
                } => (
                    "unresolved",
                    it.s(source).to_string(),
                    vec![step],
                    None,
                    Some(named_tuple(it, named)),
                ),
                Found::Unknown {
                    source,
                    step,
                    named,
                } => (
                    "unknown",
                    it.s(source).to_string(),
                    vec![step],
                    None,
                    Some(named_tuple(it, named)),
                ),
                Found::Denied {
                    source,
                    path,
                    verdict,
                    named,
                } => (
                    "denied",
                    it.s(source).to_string(),
                    path,
                    Some(verdict.name()),
                    Some(named_tuple(it, named)),
                ),
            })
            .collect())
    }

    /// What export rule `rule` reports, in order.
    fn export(&self, py: Python<'_>, rule: usize) -> PyResult<Vec<ExportTuple>> {
        let mut bound = self.link.bind(py).borrow_mut();
        let rows = self
            .inner
            .export(&mut bound.inner, rule)
            .map_err(PyValueError::new_err)?;
        Ok(rows
            .into_iter()
            .map(|row| match row {
                ExportRow::Finding {
                    symbol,
                    module,
                    label,
                    trail,
                    edge,
                    ledgerable,
                    unknown,
                    identity,
                    subject,
                } => (
                    "finding", symbol, module, label, trail, edge, ledgerable, unknown, identity,
                    subject,
                ),
                ExportRow::Unknown {
                    symbol,
                    module,
                    trail,
                    why,
                    detail,
                } => (
                    "unknown",
                    symbol,
                    module,
                    why.to_string(),
                    trail,
                    None,
                    false,
                    false,
                    Vec::new(),
                    detail,
                ),
                ExportRow::Unresolved { surface, module } => (
                    "unresolved",
                    surface,
                    module,
                    String::new(),
                    Vec::new(),
                    None,
                    false,
                    false,
                    Vec::new(),
                    String::new(),
                ),
            })
            .collect())
    }

    /// The paths coverage rule `rule` needs covered: (path, the place of the cover that names it
    /// first, module), sorted by path; and in order what it cannot tell, (what, cover, source
    /// module, surface), what "not-run" (the cover's rule did not run) or "unplaced" (an edge it
    /// cannot place). `witnesses` holds, per cover, the witness edge ids of the findings of the
    /// rule it reads (little-endian u32s), or None when that rule did not run; an edge cover's
    /// entry is ignored.
    #[expect(
        clippy::type_complexity,
        reason = "the row shape the Python side reads"
    )]
    fn coverage(
        &self,
        py: Python<'_>,
        rule: usize,
        witnesses: Vec<Option<Vec<u8>>>,
    ) -> PyResult<(
        Vec<(String, u32, Option<String>)>,
        Vec<(&'static str, u32, Option<String>, String)>,
    )> {
        let inputs = witnesses
            .iter()
            .map(|found| found.as_deref().map(ids_from).transpose())
            .collect::<PyResult<Vec<_>>>()?;
        let mut bound = self.link.bind(py).borrow_mut();
        let found = self
            .inner
            .coverage(&mut bound.inner, rule, inputs)
            .map_err(PyValueError::new_err)?;
        Ok((found.paths, found.incomplete))
    }

    /// What a layout rule or an entity inventory reports on its entities, in order, as data the
    /// rule's Python class words: (what, subject, module, count, identity), what "finding",
    /// "unknown-selection" or "unknown-value".
    #[expect(
        clippy::type_complexity,
        reason = "the row shape the Python side reads"
    )]
    fn entities(
        &self,
        py: Python<'_>,
        rule: usize,
    ) -> PyResult<Vec<(&'static str, String, Option<String>, u32, Vec<String>)>> {
        let bound = self.link.bind(py).borrow();
        self.inner
            .entity_rows(&bound.inner, rule)
            .map_err(PyValueError::new_err)
    }

    /// The groups level `level` (its place in the plan) judges: the distinct known values of its
    /// group field on the graph modules where its `select` is true, as (type, items).
    fn level_groups(&self, py: Python<'_>, level: usize) -> PyResult<Vec<Typed>> {
        let bound = self.link.bind(py).borrow();
        self.inner
            .level_groups(&bound.inner, level)
            .map_err(PyValueError::new_err)
    }

    /// The policy path globs that match no graph module's path: (list, entry, glob) places.
    fn unmatched_globs(&self, py: Python<'_>) -> Vec<(&'static str, usize, usize)> {
        let bound = self.link.bind(py).borrow();
        self.inner.unmatched_globs(&bound.inner)
    }

    /// Every name a kind holds, sorted.
    fn kind_members(&self, name: &str) -> PyResult<Vec<String>> {
        self.inner.kind_members(name).map_err(PyValueError::new_err)
    }

    /// The roots a layout rule's `within` names among the graph's module paths, sorted.
    fn layout_roots(&self, py: Python<'_>, within: &str) -> PyResult<Vec<String>> {
        let bound = self.link.bind(py).borrow();
        self.inner
            .layout_roots(&bound.inner, within)
            .map_err(PyValueError::new_err)
    }

    /// The declarations (`function`, `class`) of the symbols the module of each path defines,
    /// sorted; None for a path that no graph module has.
    fn defined_in(&self, py: Python<'_>, paths: Vec<String>) -> Vec<Option<Vec<String>>> {
        let bound = self.link.bind(py).borrow();
        self.inner.defined_in(&bound.inner, &paths)
    }

    /// The graph's (module, path) whose path a registry's `module` glob matches, by module.
    fn registry_modules(&self, py: Python<'_>, pattern: &str) -> PyResult<Vec<(String, String)>> {
        let bound = self.link.bind(py).borrow();
        self.inner
            .registry_modules(&bound.inner, pattern)
            .map_err(PyValueError::new_err)
    }

    /// The edges of `kinds`, kind by kind in graph order, that a selector (its plan tree as JSON)
    /// does not make false, each read with its source as both ends.
    fn passing<'py>(
        &self,
        py: Python<'py>,
        kinds: Vec<String>,
        selector: &str,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let mut bound = self.link.bind(py).borrow_mut();
        let ids = self
            .inner
            .passing(&mut bound.inner, &kinds, selector)
            .map_err(PyValueError::new_err)?;
        Ok(ids_bytes(py, &ids))
    }

    /// Every label set two ways on this graph that is a conflict whatever the rules read, worded
    /// as `sources::ConflictWords`.
    fn conflicts(&self, py: Python<'_>) -> Vec<ConflictWords> {
        let bound = self.link.bind(py).borrow();
        let found = self.inner.conflicts(&bound.inner);
        found
            .iter()
            .flat_map(|conflict| self.inner.conflict_words(&bound.inner, conflict))
            .collect()
    }

    /// The labels set two ways that the rules met while they ran: those met only where something
    /// reads them, worded as `conflicts` words them.
    fn met(&self, py: Python<'_>) -> Vec<ConflictWords> {
        let bound = self.link.bind(py).borrow();
        self.inner
            .met()
            .iter()
            .flat_map(|conflict| self.inner.conflict_words(&bound.inner, conflict))
            .collect()
    }

    /// A module field's value on every graph module: its distinct
    /// values as (type, items), and each module's place among them as little-endian u32s,
    /// 0xFFFFFFFF where reading the value meets a provider conflict (`module_values` reads it
    /// then). Types: unknown, none, text, bool (items "True" or "False"), set, zone (the zone's
    /// name).
    fn values<'py>(&self, py: Python<'py>, field: &str) -> PyResult<ValueColumn<'py>> {
        let (distinct, codes) = self
            .inner
            .value_column(field)
            .map_err(PyValueError::new_err)?;
        let typed = distinct
            .into_iter()
            .map(|cell| self.inner.labels.typed(cell))
            .collect();
        Ok((typed, ids_bytes(py, &codes)))
    }

    /// A module field's value at each named module, met conflicts recorded as any read records
    /// them: for a module the value column does not answer.
    fn module_values(
        &self,
        py: Python<'_>,
        field: &str,
        modules: Vec<String>,
    ) -> PyResult<Vec<Typed>> {
        let mut bound = self.link.bind(py).borrow_mut();
        self.inner
            .module_field_values(&mut bound.inner, field, &modules)
            .map_err(PyValueError::new_err)
    }

    /// `explain` of a module's labels (`sources::Explained`). `provided` is JSON: per field, what
    /// a Python provider gives the module's path now, or null.
    fn explain_labels(
        &self,
        py: Python<'_>,
        module: &str,
        provided: &str,
    ) -> PyResult<ExplainedTuple2> {
        let provided = provided_values(provided)?;
        let mut bound = self.link.bind(py).borrow_mut();
        let found = self
            .inner
            .explain_labels(&mut bound.inner, module, &provided)
            .map_err(PyValueError::new_err)?;
        Ok((found.rows, found.handout_zones, found.registry))
    }

    /// The truth of an entity selector (its plan tree as JSON) at each (module, symbol, subject),
    /// by name ("true", "false", "unknown").
    fn entity_truths(
        &self,
        py: Python<'_>,
        selector: &str,
        entities: Vec<EntityName>,
    ) -> PyResult<Vec<&'static str>> {
        let mut bound = self.link.bind(py).borrow_mut();
        let found = self
            .inner
            .entity_truths(&mut bound.inner, selector, &entities)
            .map_err(PyValueError::new_err)?;
        Ok(found.into_iter().map(Truth::name).collect())
    }

    /// Each (module, symbol, subject)'s values at `paths` (entity refs), rendered as identity
    /// columns.
    fn entity_identities(
        &self,
        py: Python<'_>,
        paths: Vec<Vec<String>>,
        entities: Vec<EntityName>,
    ) -> PyResult<Vec<Vec<String>>> {
        let mut bound = self.link.bind(py).borrow_mut();
        self.inner
            .entity_identities(&mut bound.inner, &paths, &entities)
            .map_err(PyValueError::new_err)
    }

    /// The directories without `__init__.py` that hold graph modules: (dotted name, directory).
    fn namespace_directories(&self) -> Vec<(String, String)> {
        self.inner.namespace_directories()
    }

    /// Each graph module's registry, by its place in the plan's registries, as little-endian
    /// u32s; 0xFFFFFFFF where no registry holds the module.
    fn registries<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        ids_bytes(py, &self.inner.registry_column())
    }
}

/// Labels of paths with no link: owners at report time (`path_labels`).
#[pyclass(module = "hoglint_native", unsendable)]
pub(crate) struct PathLabels {
    inner: CorePathLabels,
}

#[pymethods]
impl PathLabels {
    /// Reads the label plan (JSON: fields, assigns, zones) over the graph's modules and their
    /// paths; no module is labelled until it is asked for.
    #[new]
    fn new(plan: &str, modules: Vec<String>, paths: Vec<String>) -> PyResult<PathLabels> {
        let inner = CorePathLabels::new(plan, modules, paths).map_err(PyValueError::new_err)?;
        Ok(PathLabels { inner })
    }

    /// The label of module field `field` on `module` as (type, items); `provided` is JSON: what
    /// a Python provider gives the module's path for the field, or null.
    fn label(&mut self, field: &str, module: &str, provided: &str) -> PyResult<Typed> {
        let provided: Option<ProviderValuePlan> =
            serde_json::from_str(provided).map_err(|error| {
                PyValueError::new_err(format!("a provider value that does not parse: {error}"))
            })?;
        self.inner
            .label(field, module, provided.as_ref())
            .map_err(PyValueError::new_err)
    }
}
