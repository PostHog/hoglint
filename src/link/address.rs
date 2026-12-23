//! Edge identity by provenance address (D254).
//!
//! An edge's handle is its place in the link's table, which any change of an earlier producer
//! moves. Its address names where it came from instead: a core edge by its file, the producer
//! pass that pushed it and its place among that file's rows of the pass; a pack edge by its
//! pack, its step (the row's producer), the item that made it and its place among that item's
//! rows. An address is unique within one link and the same in independent builds of one
//! snapshot. Nothing is promised across edits: an edit before an edge in its file moves the
//! ordinal. So an address comes with the digest of the row as its producer made it, before any
//! refinement, and a reader that finds another row there treats the address as gone.

use super::Link;
use super::answer::PASSES;
use super::intern::Sid;
use crate::hex;
use rustc_hash::{FxHashMap, FxHashSet};
use sha2::{Digest, Sha256};

/// Where an edge came from. `file` is a record of the snapshot, `pass` one of `PASSES`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum Address {
    Core {
        file: u32,
        pass: u8,
        ordinal: u32,
    },
    Pack {
        pack: Sid,
        step: Sid,
        item: Sid,
        ordinal: u32,
    },
}

/// The leading bytes of a SHA-256 over the row as its producer made it.
pub type RowDigest = [u8; 16];

/// An address in words: (origin, stage, key, ordinal). A core edge is ("core", pass, path,
/// ordinal), a pack edge (pack, step, item, ordinal).
pub type AddressText = (String, String, String, u32);

/// Feeds a hash with length-prefixed fields, so no two rows share an encoding.
struct Canonical(Sha256);

impl Canonical {
    fn text(&mut self, text: &str) {
        self.0.update((text.len() as u64).to_le_bytes());
        self.0.update(text.as_bytes());
    }

    fn number(&mut self, value: u64) {
        self.0.update(value.to_le_bytes());
    }

    fn finish(self) -> RowDigest {
        let full = self.0.finalize();
        let mut out = [0u8; 16];
        out.copy_from_slice(&full[..16]);
        out
    }
}

impl Link {
    /// The address of every edge, by id: core rows count per (file, pass), pack rows per
    /// (pack, step, item), each in table order.
    pub fn edge_addresses(&self) -> Vec<Address> {
        let edges = &self.edges;
        let mut out = Vec::with_capacity(edges.len());
        let mut core: FxHashMap<(u32, u8), u32> = FxHashMap::default();
        for id in 0..edges.core_len() as u32 {
            let row = edges.core_row(id);
            let next = core.entry((row.file, row.pass)).or_insert(0);
            out.push(Address::Core {
                file: row.file,
                pass: row.pass,
                ordinal: *next,
            });
            *next += 1;
        }
        let mut pack: FxHashMap<(Sid, Sid, Sid), u32> = FxHashMap::default();
        let mut runs = edges.pack_runs.iter().peekable();
        let mut current = (EMPTY, EMPTY);
        for (at, row) in edges.pack.iter().enumerate() {
            while let Some(run) = runs.next_if(|run| run.start as usize <= at) {
                current = (run.pack, run.item);
            }
            let (pack_name, item) = current;
            let next = pack.entry((pack_name, row.producer, item)).or_insert(0);
            out.push(Address::Pack {
                pack: pack_name,
                step: row.producer,
                item,
                ordinal: *next,
            });
            *next += 1;
        }
        out
    }

    /// An address in words.
    pub fn address_text(&self, address: &Address) -> AddressText {
        let it = &self.core.it;
        match *address {
            Address::Core {
                file,
                pass,
                ordinal,
            } => (
                "core".to_string(),
                PASSES[pass as usize].to_string(),
                self.core.facts.files[file as usize].path.to_string(),
                ordinal,
            ),
            Address::Pack {
                pack,
                step,
                item,
                ordinal,
            } => (
                it.s(pack).to_string(),
                it.s(step).to_string(),
                it.s(item).to_string(),
                ordinal,
            ),
        }
    }

    /// The digest of edge `id` as its producer made it: every field but those a refinement
    /// sets or adds, in words, so it does not depend on the interner.
    pub fn unrefined_digest(&self, id: u32) -> RowDigest {
        let core = &self.core;
        let it = &core.it;
        let edges = &self.edges;
        let mut hash = Canonical(Sha256::new());
        let (module, scope) = self.site_of(id);
        let (line, col) = self.line_col(id);
        hash.text(it.s(edges.kind_of(id)));
        hash.text(it.s(edges.producer_of(id)));
        hash.text(self.path_of_edge(id));
        hash.text(it.s(module));
        hash.text(it.s(scope));
        hash.number(u64::from(line));
        hash.number(u64::from(col));
        hash.text(it.s(edges.surface_of(id)));
        let targets = edges.targets_of(id);
        hash.number(targets.len() as u64);
        for &target in targets {
            hash.text(it.s(target.m));
            hash.text(it.s(target.s));
        }
        hash.text(edges.res_of(id).name());
        hash.number(u64::from(edges.ctx_of(id)));
        let via = edges.via_of_id(id);
        hash.number(via.len() as u64);
        for &hop in via {
            hash.text(it.s(hop.m));
            hash.text(it.s(hop.s));
        }
        hash.text(it.s(edges.use_of(id)));
        let (shape, detail) = edges
            .local_pack(id)
            .map_or((EMPTY, EMPTY), |pack| (pack.shape, pack.shape_detail));
        hash.text(it.s(shape));
        hash.text(it.s(detail));
        let attrs = edges.own_attrs(id);
        hash.number(attrs.len() as u64);
        for &(key, value) in attrs {
            hash.text(it.s(key));
            hash.text(it.s(value));
        }
        hash.finish()
    }

    /// Every edge's address in words with its digest, by id.
    pub fn addressed_edges(&self) -> Vec<(AddressText, RowDigest)> {
        self.edge_addresses()
            .iter()
            .enumerate()
            .map(|(id, address)| (self.address_text(address), self.unrefined_digest(id as u32)))
            .collect()
    }

    /// (edges, edges whose address an earlier edge has, a digest of every (address, row
    /// digest) pair in address order): two builds of one snapshot that agree on the digest
    /// give every address the same row.
    pub fn address_summary(&self) -> (usize, usize, String) {
        let mut pairs = self.addressed_edges();
        let duplicates = {
            let mut seen: FxHashSet<&AddressText> = FxHashSet::default();
            pairs.iter().filter(|(text, _)| !seen.insert(text)).count()
        };
        pairs.sort_unstable();
        let mut hash = Canonical(Sha256::new());
        for ((origin, stage, key, ordinal), digest) in &pairs {
            hash.text(origin);
            hash.text(stage);
            hash.text(key);
            hash.number(u64::from(*ordinal));
            hash.0.update(digest);
        }
        (pairs.len(), duplicates, hex(&hash.finish()))
    }
}

impl Link {
    /// Compare the assembled graph before packs can add or refine an
    /// edge. The row digest omits owner ordinals, so compare those too.
    pub fn same_rows(&self, other: &Self) -> bool {
        self.edges.core_len() == other.edges.core_len()
            && (0..self.edges.core_len()).all(|i| {
                let a = self.edges.core_row(i as u32);
                let b = other.edges.core_row(i as u32);
                (a.file, a.pass, a.owner, a.scope) == (b.file, b.pass, b.owner, b.scope)
                    && self.unrefined_digest(i as u32) == other.unrefined_digest(i as u32)
            })
    }

    /// The remaining producer tables use link-local string ids. Only
    /// map and set order is immaterial. Sequence order is observable.
    pub fn state_tables(&self) -> Vec<(&'static str, serde_json::Value)> {
        use serde_json::json;
        let it = &self.core.it;
        let pair = |&(m, n): &(Sid, Sid)| (it.s(m), it.s(n));
        let mut sequences = self
            .sequences
            .iter()
            .map(|(key, items)| {
                (
                    pair(key),
                    items
                        .iter()
                        .map(|e| e.map(|e| (it.s(e.m), it.s(e.s))))
                        .collect::<Vec<_>>(),
                )
            })
            .collect::<Vec<_>>();
        sequences.sort_unstable();
        let mut causes = self
            .unread_causes
            .iter()
            .map(|(key, cause)| (pair(key), cause))
            .collect::<Vec<_>>();
        causes.sort_unstable();
        let loads = self
            .computed_loads
            .iter()
            .map(|(m, words)| (it.s(*m), words))
            .collect::<Vec<_>>();
        let names = |field: usize, set: &FxHashSet<(Sid, Sid)>| {
            let mut rows = if let Some(postings) = &self.membership {
                postings[field].iter().map(pair).collect::<Vec<_>>()
            } else {
                set.iter().map(pair).collect::<Vec<_>>()
            };
            rows.sort_unstable();
            json!(rows)
        };
        vec![
            ("sequences", json!(sequences)),
            ("unread_causes", json!(causes)),
            ("computed_loads", json!(loads)),
            ("computed_reads", names(3, &self.computed_reads)),
            ("rebound_imports", names(2, &self.rebound_imports)),
            ("bound", names(1, &self.bound)),
            ("defined", names(0, &self.defined)),
        ]
    }
}

use super::intern::{EMPTY, Interner};
use super::produce::{EdgeStore, PackRow};
pub(super) type Writer = [u8; 16];
pub(super) type WriterAddress = (Writer, u32);

pub(super) fn writer(fields: &[&str]) -> Writer {
    let mut sha = Sha256::new();
    for field in fields {
        sha.update((field.len() as u64).to_le_bytes());
        sha.update(field.as_bytes());
    }
    sha.finalize()[..16].try_into().expect("digest prefix")
}

/// The source is part of the key because an item can emit for several
/// modules. Never interpret an ordinal from another snapshot as a slot.
#[derive(Default)]
pub(super) struct PackIndex {
    pack: Vec<WriterAddress>,
    items: FxHashMap<Writer, Vec<u32>>,
}
impl PackIndex {
    fn new(edges: &EdgeStore, it: &Interner) -> Self {
        let mut book = Self::default();
        let mut runs = edges.pack_runs.iter().peekable();
        let mut active = (EMPTY, EMPTY);
        let mut keys = FxHashMap::<(Sid, Sid, Sid, Sid), Writer>::default();
        for (i, row) in edges.pack.iter().enumerate() {
            while let Some(run) = runs.next_if(|r| r.start as usize <= i) {
                active = (run.pack, run.item);
            }
            let key = *keys
                // One item (especially an unkeyed fold) may emit for
                // many sources. Their relation shards move independently.
                .entry((active.0, row.producer, active.1, row.module))
                .or_insert_with(|| {
                    writer(&[
                        it.s(active.0),
                        it.s(row.producer),
                        it.s(active.1),
                        it.s(row.module),
                    ])
                });
            let handles = book.items.entry(key).or_default();
            book.pack.push((key, handles.len() as u32));
            handles.push(i as u32);
        }

        book
    }
    pub(super) fn address(&self, slot: u32) -> WriterAddress {
        self.pack[slot as usize]
    }
    pub(super) fn slot(&self, (key, n): &WriterAddress) -> Option<u32> {
        self.items.get(key)?.get(*n as usize).copied()
    }
}
impl EdgeStore {
    pub(super) fn pack_index(&self, it: &Interner) -> &std::sync::Arc<PackIndex> {
        self.by_item
            .get_or_init(|| std::sync::Arc::new(PackIndex::new(self, it)))
    }
    pub(super) fn pack_row(
        &self,
        it: &Interner,
        address: &WriterAddress,
    ) -> Option<(u32, &PackRow)> {
        let slot = self.pack_index(it).slot(address)?;
        Some((self.rows.len() as u32 + slot, self.pack.get(slot as usize)?))
    }
}

#[cfg(test)]
mod tests {
    use crate::link::{
        intern::Interner,
        produce::{EdgeStore, PackRow, PackRun},
        scope::Res,
    };
    #[test]
    fn pack_witness_survives_an_earlier_item() {
        let mut it = Interner::new();
        let wanted = it.intern("wanted");
        let earlier = it.intern("earlier");
        let make = |items: &[u32]| {
            let mut store = EdgeStore::default();
            for &item in items {
                store.pack_runs.push(PackRun {
                    start: store.pack.len() as u32,
                    pack: 0,
                    item,
                });
                store.pack.push(PackRow {
                    kind: 0,
                    producer: 0,
                    path: 0,
                    file: 0,
                    module: 0,
                    scope: 0,
                    line: 0,
                    col: 0,
                    surface: item,
                    targets: (0, 0),
                    res: Res::Resolved,
                    ctx: 0,
                    via: (0, 0),
                    use_: 0,
                    shape: 0,
                    shape_detail: 0,
                    attrs: (0, 0),
                });
            }
            store
        };
        let parent = make(&[wanted]);
        let child = make(&[earlier, wanted]);
        let addr = parent.pack_index(&it).address(0);
        let (id, row) = child.pack_row(&it, &addr).unwrap();
        assert_eq!(id, 1);
        assert_eq!(row.surface, wanted);
        assert!(make(&[earlier]).pack_row(&it, &addr).is_none());
        assert!(child.pack_row(&it, &(addr.0, 1)).is_none());
    }
}
