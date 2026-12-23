//! Candidate paths for questions actually asked by reverse name lookups.
//! The posting is a superset. Only the producer decides whether a chain
//! reaches the name, including through an alias in another file.

use super::answer::FileWork;
use super::facts::{FileFacts, V};
use super::intern::Interner;
use super::resolve::{Core, import_surface};
use super::scope::Scope;
use super::trace::Kind;
use std::collections::{BTreeMap, BTreeSet};

pub type Index = BTreeMap<String, BTreeMap<String, BTreeSet<String>>>;

/// Only questions and external inheritance roots survive across the
/// producer boundary. Keep duplicates across owners: dropping one file
/// must not withdraw a question still asked by another.
type Names = Vec<(String, String)>;
pub type Participants = BTreeMap<String, (Names, Names)>;

pub(super) fn update(
    core: &mut Core,
    scopes: &[Scope],
    work: &[Option<FileWork>],
    previous: &Index,
    dirty: &[bool],
) -> Index {
    let mut next = Index::new();
    for file in work.iter().flatten() {
        for &(module, name, kinds) in &file.reads {
            if kinds & (1 << Kind::Used as u8) == 0 {
                continue;
            }
            let name = core.it.s(name);
            if name.is_empty() || name == "*" {
                continue;
            }
            next.entry(core.it.s(module).to_owned())
                .or_default()
                .entry(name.to_owned())
                .or_default();
        }
    }
    complete(core, scopes, previous, dirty, next)
}

pub(super) fn complete(
    core: &mut Core,
    scopes: &[Scope],
    previous: &Index,
    dirty: &[bool],
    mut next: Index,
) -> Index {
    if next.is_empty() {
        return next;
    }
    let path = |scope: &Scope| core.facts.files[scope.file as usize].path.as_ref();
    let clean: BTreeSet<_> = scopes
        .iter()
        .zip(dirty)
        .filter(|(_, d)| !**d)
        .map(|(s, _)| path(s))
        .collect();
    let mut new_query = false;
    for (module, names) in &mut next {
        for (name, paths) in names {
            if let Some(old) = previous.get(module).and_then(|m| m.get(name)) {
                paths.extend(old.iter().filter(|p| clean.contains(p.as_str())).cloned());
            } else {
                new_query = true;
            }
        }
    }
    // A newly asked name has no certified negatives. Its first lookup
    // scans broadly, and the complete consumer inputs seed future hits.
    for (scope, changed) in scopes.iter().zip(dirty) {
        if new_query || *changed {
            let file = &core.facts.files[scope.file as usize];
            include(&mut next, &mut core.it, scope, file);
        }
    }
    next
}

fn include(index: &mut Index, it: &mut Interner, scope: &Scope, file: &FileFacts) {
    for row in &file.imports {
        let (_, _, source) = import_surface(it, scope.module, scope.is_package, row);
        let Some(names) = source.and_then(|m| index.get_mut(it.s(m))) else {
            continue;
        };
        for (spelling, candidates) in names {
            // A plain import counts when star lookup is disabled. The
            // owner's exports may flip that choice without touching us.
            if row
                .name
                .is_none_or(|n| it.s(n) == spelling || it.s(n) == "*")
            {
                candidates.insert(file.path.to_string());
            }
        }
    }
    let mut chain = |text: &str| {
        for (i, _) in text.match_indices('.') {
            let suffix = &text[i + 1..];
            for names in index.values_mut() {
                for (name, paths) in names.iter_mut() {
                    if suffix.starts_with(name.as_str()) {
                        paths.insert(file.path.to_string());
                    }
                }
            }
        }
    };
    for row in &file.refs {
        chain(&row.chain);
    }
    for row in &file.uses {
        chain(it.s(row.attrs));
    }
    for row in &file.escapes {
        if let Some(text) = it.s(row.name).strip_prefix(['!', '@']) {
            chain(text);
        }
    }
    for row in &file.assigns {
        for target in &row.targets {
            if let V::Chain(n) = target {
                chain(it.s(*n));
            }
        }
    }
}

/// Preserve discovery order because the query stops at its first hit.
/// Only unchanged records may use a negative from the previous root.
pub(super) fn candidates(
    index: &Index,
    module: &str,
    name: &str,
    owners: usize,
    by_path: &rustc_hash::FxHashMap<&str, usize>,
    dirty: &[usize],
) -> Vec<usize> {
    let Some(paths) = index.get(module).and_then(|names| names.get(name)) else {
        return (0..owners).collect();
    };
    let mut selected = dirty.to_vec();
    selected.extend(
        paths
            .iter()
            .filter_map(|path| by_path.get(path.as_str()).copied()),
    );
    selected.sort_unstable();
    selected.dedup();
    selected
}
