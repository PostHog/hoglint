//! A demand is a prefetch hint only. A stale hint cannot authorize
//! reuse, and conflicting fingerprints just load extra records.

use super::answer::FileWork;
use super::facts::FileFacts;
use super::resolve::Core;
use super::trace::Kind;
use std::hash::{DefaultHasher, Hash, Hasher};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

pub fn fingerprint(path: &str) -> u32 {
    let mut hasher = DefaultHasher::new();
    path.hash(&mut hasher);
    hasher.finish() as u32
}

#[derive(Default)]
pub(super) struct Demand {
    active: Option<Arc<AtomicUsize>>,
    last: AtomicUsize,
    readers: Mutex<Vec<usize>>,
}

// Reserve the high bit so a successful scan never seeds its entire search.
const REVERSE: usize = 1 << (usize::BITS - 1);

pub(super) fn reverse_reader(owner: usize) -> usize {
    REVERSE | (owner + 1)
}

impl Demand {
    pub(super) fn note(&self) {
        let Some(active) = &self.active else {
            return;
        };
        let owner = active.load(Ordering::Relaxed);
        if owner & REVERSE != 0 {
            return;
        }
        if owner != 0 && self.last.load(Ordering::Relaxed) != owner {
            self.last.store(owner, Ordering::Relaxed);
            self.readers
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner)
                .push(owner - 1);
        }
    }
}

pub(super) fn observe(files: &mut [FileFacts], record: bool) -> Arc<AtomicUsize> {
    let active = Arc::new(AtomicUsize::new(0));
    if record {
        for file in files {
            file.demand = Demand {
                active: Some(active.clone()),
                ..Demand::default()
            };
        }
    }
    active
}

pub(super) fn finish(core: &Core, work: &mut [Option<FileWork>]) {
    let paths: Vec<_> = core
        .facts
        .files
        .iter()
        .map(|f| fingerprint(&f.path))
        .collect();
    for (record, &key) in core.facts.files.iter().zip(&paths) {
        let readers = record
            .demand
            .readers
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        for &owner in readers.iter() {
            if let Some(file) = &mut work[owner] {
                file.demand.push(key);
            }
        }
    }
    // A hit in another owner's memo may skip the actual dereference.
    // Include the files behind the memo's transitive trace too.
    let mask = [
        Kind::Found,
        Kind::Missing,
        Kind::Stars,
        Kind::Lazy,
        Kind::Names,
        Kind::Class,
        Kind::Def,
        Kind::Alias,
        Kind::Lines,
    ]
    .into_iter()
    .fold(0u32, |mask, k| mask | (1 << k as u8));
    for file in work.iter_mut().flatten() {
        for &(m, _, bits) in &file.reads {
            if bits & mask == 0 {
                continue;
            }
            for &id in core
                .index
                .path_of
                .get(&m)
                .into_iter()
                .chain(core.index.stub_of.get(&m))
            {
                file.demand.push(paths[id as usize]);
            }
        }
        file.demand.sort_unstable();
        file.demand.dedup();
    }
}

pub(super) fn reverse(
    core: &Core,
    work: &mut [Option<FileWork>],
    used: &super::used::Index,
    dirty: &[bool],
) {
    for (slot, changed) in work.iter_mut().zip(dirty) {
        let Some(file) = slot else {
            continue;
        };
        if !changed {
            continue;
        }
        for &(m, n, bits) in &file.reads {
            if bits & (1 << Kind::Used as u8) != 0
                && let Some(paths) = used
                    .get(core.it.s(m))
                    .and_then(|by_name| by_name.get(core.it.s(n)))
            {
                file.demand
                    .extend(paths.iter().map(|path| fingerprint(path)));
            }
        }
        file.demand.sort_unstable();
        file.demand.dedup();
    }
}
