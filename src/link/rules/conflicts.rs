//! Labels set two ways (D44): the evaluator finds them and gives their parts and sources
//! (`sources.rs`); Python words them and raises the config error.
//!
//! Some are found before any rule runs. The rest are met
//! only where a rule reads them: a symbol label outside the graph's symbols, and a module's
//! provider labels.

use super::Rules;
use super::env::Cx;
use super::labels::{Assign, FieldKind};
use super::plan::SetValue;
use super::symbols::SymbolFacts;
use crate::link::Link;
use rustc_hash::{FxHashMap, FxHashSet};
use std::sync::Mutex;

/// A label set two ways, by the entity Python words it for.
#[derive(Clone, PartialEq, Eq, Hash, PartialOrd, Ord, Debug)]
pub enum Conflict {
    /// A graph module's field that two sources set apart.
    Module(u32, usize),
    /// Leaf zones that all claim a graph module's path.
    Zones(u32),
    /// A name two kinds hold.
    Kind(String),
    /// A symbol's field that symbol assignments set apart.
    Symbol(String, usize),
    /// A graph module whose provider labels disagree with another source
    ///.
    Provided(u32),
}

/// What a conflict between two assignment values compares (`repr`).
pub fn conflict_key(value: &SetValue) -> (u8, &str) {
    match value {
        SetValue::Text(text) => (0, text),
        SetValue::Bool(true) => (1, "True"),
        SetValue::Bool(false) => (1, "False"),
        SetValue::Items(_) => (2, ""),
        SetValue::Other(_, repr) => (3, repr),
    }
}

/// The conflicts one call met while it read labels: a value of the call, never of the rules, so
/// what a call meets does not depend on the calls before it. The caller gets it back with the
/// call's answer and unions it with the others.
#[derive(Default)]
pub struct Met(Mutex<FxHashSet<Conflict>>);

impl Met {
    /// Records a conflict a read met.
    pub fn meet(&self, conflict: Conflict) {
        self.0
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .insert(conflict);
    }

    /// The conflicts met, sorted.
    #[must_use]
    pub fn sorted(self) -> Vec<Conflict> {
        let mut out: Vec<Conflict> = self
            .0
            .into_inner()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .into_iter()
            .collect();
        out.sort();
        out
    }
}

impl Rules {
    /// Every conflict found before any rule runs, whatever the rules read:
    /// module labels, kinds, and symbol assignments where two rivals reach a symbol's path.
    pub fn conflicts(&self, link: &Link) -> Result<Vec<Conflict>, String> {
        let met = Met::default();
        let cx = self.cx(link, &met)?;
        let mut out: Vec<Conflict> = self
            .labels
            .conflicts
            .iter()
            .map(|&(module, field)| match field {
                Some(field) => Conflict::Module(module, field),
                None => Conflict::Zones(module),
            })
            .collect();
        let mut kinds: Vec<_> = self
            .kind_sets
            .conflicts()
            .into_iter()
            .map(Conflict::Kind)
            .collect();
        kinds.sort();
        out.extend(kinds);
        out.extend(self.symbol_conflicts(cx));
        out.extend(met.sorted());
        out.extend(self.met_labelling.iter().cloned());
        Ok(out)
    }

    /// A read of a module field's value on graph module `at`: the provider labels it reads may be
    /// set two ways.
    pub fn read_module_field(&self, met: &Met, field: usize, at: u32) {
        if !self.tainted.is_empty() && self.tainted.contains(&(field, at)) {
            met.meet(Conflict::Provided(at));
        }
    }

    /// The non-set fields two symbol assignments set to different values
    ///.
    pub fn contested_fields(&self) -> Vec<usize> {
        let assigns = &self.labels.assigns;
        let mut keys: FxHashMap<usize, Vec<(u8, &str)>> = FxHashMap::default();
        for &at in &self.symbol_assigns {
            for (field, spec) in self.labels.fields.iter().enumerate() {
                if spec.kind == FieldKind::Set {
                    continue;
                }
                for value in assigns[at].sets_of(field) {
                    let found = keys.entry(field).or_default();
                    if !found.contains(&conflict_key(value)) {
                        found.push(conflict_key(value));
                    }
                }
            }
        }
        let mut out: Vec<usize> = keys
            .into_iter()
            .filter(|(_, found)| found.len() > 1)
            .map(|(field, _)| field)
            .collect();
        out.sort_unstable();
        out
    }

    /// Symbol assignments set two ways: only symbols whose path two rival assignments
    /// reach are labelled.
    fn symbol_conflicts(&self, cx: Cx<'_>) -> Vec<Conflict> {
        let link = cx.link;
        let contested = self.contested_fields();
        let assigns = &self.labels.assigns;
        let rivals: Vec<&Assign> = self
            .symbol_assigns
            .iter()
            .map(|&at| &assigns[at])
            .filter(|assign| {
                contested
                    .iter()
                    .any(|&field| assign.sets_of(field).next().is_some())
            })
            .collect();
        if rivals.len() < 2 {
            return Vec::new();
        }
        let mut reached: FxHashMap<Option<u32>, bool> = FxHashMap::default();
        let mut out = Vec::new();
        for name in SymbolFacts::all_symbols(link) {
            let symbol = link.core.it.s(name);
            let at = cx.module_of_symbol(symbol).map(|(_, at)| at);
            let contested_here = *reached.entry(at).or_insert_with(|| {
                let path = at.map(|at| self.module_path(link, at));
                rivals.iter().filter(|assign| assign.allows(path)).count() > 1
            });
            if !contested_here {
                continue;
            }
            for field in self.symbol_fields_set_apart(link, symbol, at) {
                out.push(Conflict::Symbol(symbol.to_string(), field));
            }
        }
        let mut seen = FxHashSet::default();
        out.retain(|conflict| seen.insert(conflict.clone()));
        out
    }

    /// The fields the symbol assignments that reach a symbol set apart.
    fn symbol_fields_set_apart(&self, link: &Link, symbol: &str, at: Option<u32>) -> Vec<usize> {
        let path = at.map(|at| self.module_path(link, at));
        let matching: Vec<&Assign> = self
            .symbol_assigns
            .iter()
            .map(|&at| &self.labels.assigns[at])
            .filter(|assign| self.symbol_matches(link, assign, symbol, path))
            .collect();
        (0..self.labels.fields.len())
            .filter(|&field| {
                if self.labels.fields[field].kind == FieldKind::Set {
                    return false;
                }
                let candidates: Vec<(&SetValue, bool)> = matching
                    .iter()
                    .flat_map(|assign| assign.sets_of(field).map(|value| (value, assign.overrides)))
                    .collect();
                set_apart(&candidates)
            })
            .collect()
    }
}

/// Whether candidates of one field disagree once the overriding ones win
///.
pub fn set_apart(candidates: &[(&SetValue, bool)]) -> bool {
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
    pool.iter()
        .any(|value| conflict_key(value) != conflict_key(pool[0]))
}
